"""Tests for verify-googlebot.py. The IP range lists come from a local
server (see conftest.py), so the suite runs offline."""

from __future__ import annotations

import gzip
import ipaddress
import json
import os
import time

import pytest
from conftest import GOOGLEBOT_UA, SMARTPHONE_UA, combined, load_script, run_main

vg = load_script("verify-googlebot.py", "verify_googlebot")

NETS = {
    "common-crawlers": [ipaddress.ip_network("66.249.64.0/19")],
    "special-crawlers": [ipaddress.ip_network("108.177.2.0/24")],
    "user-triggered-fetchers-google": [ipaddress.ip_network("142.250.32.0/24")],
}

ADSBOT_UA = "AdsBot-Google (+http://www.google.com/adsbot.html)"
FEEDFETCHER_UA = "FeedFetcher-Google; (+http://www.google.com/feedfetcher.html)"
BROWSER_UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36"


@pytest.fixture
def ranges(range_server, monkeypatch, tmp_path):
    """Point the script at the local range server; return the cache dir."""
    monkeypatch.setattr(vg, "RANGE_LISTS", {
        name: range_server.url(f"/{name}.json") for name in vg.RANGE_LISTS
    })
    return tmp_path / "cache"


def write_log(tmp_path, *lines, name="access.log"):
    path = tmp_path / name
    path.write_text("".join(lines))
    return path


# ---------------------------------------------------------------- parsing


def test_parse_line_combined_takes_last_quoted_field_as_ua():
    assert vg.parse_line(combined(ua=SMARTPHONE_UA), 1, None) == ("66.249.66.1", SMARTPHONE_UA)


def test_ua_field_returns_the_whole_quoted_user_agent():
    # The README's --ua-field 12 is where the UA starts in the combined
    # format; the field must run to the closing quote, not stop at the
    # first space.
    assert vg.parse_line(combined(ua=SMARTPHONE_UA), 1, 12) == ("66.249.66.1", SMARTPHONE_UA)


def test_negative_field_counts_from_the_end():
    line = f'"{GOOGLEBOT_UA}" 200 66.249.66.1\n'
    assert vg.parse_line(line, -1, 1) == ("66.249.66.1", GOOGLEBOT_UA)


def test_apache_escaped_quote_inside_ua_is_kept():
    ua = r'Mozilla/5.0 \"x\" (compatible; Googlebot/2.1)'
    assert vg.parse_line(combined(ua=ua), 1, None)[1] == ua


def test_line_without_quoted_field_is_unparseable():
    assert vg.parse_line("66.249.66.1 GET /\n", 1, None) is None
    assert vg.parse_line("\n", 1, None) is None


# ----------------------------------------------------------- UA matching


@pytest.mark.parametrize("ua", [GOOGLEBOT_UA, SMARTPHONE_UA, "Googlebot/2.1 (+http://www.google.com/bot.html)"])
def test_strict_mode_accepts_googlebot(ua):
    assert vg.ua_matches_googlebot(ua, vg.STRICT_GOOGLEBOT_TOKENS)


@pytest.mark.parametrize("ua", ["Googlebot-Image/1.0", "Googlebot-Video/1.0", "NotGooglebot/1.0"])
def test_strict_mode_rejects_other_tokens(ua):
    assert not vg.ua_matches_googlebot(ua, vg.STRICT_GOOGLEBOT_TOKENS)


@pytest.mark.parametrize("ua", [
    "Googlebot-Image/1.0", "GoogleOther-Image/1.0", ADSBOT_UA, FEEDFETCHER_UA,
    "Mozilla/5.0 (Linux; Android 6.0.1) (compatible; AdsBot-Google-Mobile; +http://www.google.com/mobile/adsbot.html)",
    "Mozilla/5.0 (X11; Linux x86_64; Storebot-Google/1.0) AppleWebKit/537.36",
])
def test_family_mode_accepts_google_crawler_tokens(ua):
    assert vg.ua_matches_googlebot(ua, vg.GOOGLEBOT_TOKENS)


def test_family_mode_rejects_browsers():
    assert not vg.ua_matches_googlebot(BROWSER_UA, vg.GOOGLEBOT_TOKENS)
    assert not vg.ua_matches_googlebot("", vg.GOOGLEBOT_TOKENS)


# ----------------------------------------------------------- IP matching


def test_ipv4_mapped_ipv6_matches_ipv4_ranges():
    assert vg.ip_in_networks("::ffff:66.249.66.1", NETS["common-crawlers"])


def test_invalid_ip_matches_nothing():
    assert not vg.ip_in_networks("not-an-ip", NETS["common-crawlers"])


@pytest.mark.parametrize(("ip", "ua", "verdict"), [
    ("66.249.66.1", GOOGLEBOT_UA, "accepted"),
    ("::ffff:66.249.66.1", GOOGLEBOT_UA, "accepted"),
    # Each crawler is checked against the list Google publishes it in.
    ("108.177.2.1", ADSBOT_UA, "accepted"),
    ("142.250.32.1", FEEDFETCHER_UA, "accepted"),
    ("108.177.2.1", GOOGLEBOT_UA, "rejected_ip"),
    ("66.249.66.1", ADSBOT_UA, "rejected_ip"),
    ("203.0.113.5", GOOGLEBOT_UA, "rejected_ip"),
    ("66.249.66.1", BROWSER_UA, "rejected_ua"),
    ("203.0.113.5", BROWSER_UA, "rejected_both"),
])
def test_classify(ip, ua, verdict):
    assert vg.classify(vg.parse_ip(ip), ua, vg.GOOGLEBOT_TOKENS, NETS) == verdict


def test_every_token_maps_to_a_known_list():
    assert set(vg.CRAWLER_TOKENS.values()) <= set(vg.RANGE_LISTS)
    # User-owned App Engine and Apps Script IPs must never verify a crawler.
    assert "user-triggered-fetchers" not in vg.RANGE_LISTS


def test_range_urls_point_at_googles_current_location():
    for name, url in vg.RANGE_LISTS.items():
        assert url == f"https://developers.google.com/static/crawling/ipranges/{name}.json"


# ------------------------------------------------------- range list cache


def test_ranges_are_fetched_cached_and_reused(ranges, range_server):
    first = vg.load_ranges(vg.GOOGLEBOT_TOKENS, str(ranges))
    assert set(first) == set(vg.RANGE_LISTS)
    assert sorted(p.name for p in ranges.iterdir()) == sorted(f"{n}.json" for n in vg.RANGE_LISTS)
    count = len(range_server.requests)
    vg.load_ranges(vg.GOOGLEBOT_TOKENS, str(ranges))
    assert len(range_server.requests) == count


def test_strict_mode_fetches_only_common_crawlers(ranges, range_server):
    assert set(vg.load_ranges(vg.STRICT_GOOGLEBOT_TOKENS, str(ranges))) == {"common-crawlers"}
    assert range_server.requests == ["/common-crawlers.json"]


def test_stale_cache_is_used_when_refresh_fails(ranges, range_server, capsys):
    vg.load_ranges(vg.STRICT_GOOGLEBOT_TOKENS, str(ranges))
    cache_file = ranges / "common-crawlers.json"
    old = time.time() - 2 * vg.CACHE_TTL_SECONDS
    os.utime(cache_file, (old, old))
    range_server.status = 500
    nets = vg.load_ranges(vg.STRICT_GOOGLEBOT_TOKENS, str(ranges))
    assert vg.ip_in_networks("66.249.66.1", nets["common-crawlers"])
    assert "using the cached copy" in capsys.readouterr().err


def test_corrupt_cache_is_refetched(ranges, range_server):
    ranges.mkdir()
    (ranges / "common-crawlers.json").write_text("{not json")
    nets = vg.load_ranges(vg.STRICT_GOOGLEBOT_TOKENS, str(ranges))
    assert vg.ip_in_networks("66.249.66.1", nets["common-crawlers"])
    assert json.loads((ranges / "common-crawlers.json").read_text())["prefixes"]


def test_refresh_ignores_a_fresh_cache(ranges, range_server):
    vg.load_ranges(vg.STRICT_GOOGLEBOT_TOKENS, str(ranges))
    vg.load_ranges(vg.STRICT_GOOGLEBOT_TOKENS, str(ranges), refresh=True)
    assert range_server.requests == ["/common-crawlers.json"] * 2


# -------------------------------------------------------------------- CLI

SAMPLE = [
    combined("66.249.66.1", "GET /a HTTP/1.1", ua=SMARTPHONE_UA),
    combined("::ffff:66.249.66.1", "GET /b HTTP/1.1"),
    combined("108.177.2.1", "GET /landing HTTP/1.1", ua=ADSBOT_UA),
    combined("66.249.66.1", "GET /img.png HTTP/1.1", ua="Googlebot-Image/1.0"),
    combined("203.0.113.5", "GET /admin HTTP/1.1"),
    combined("66.249.66.1", "GET /c HTTP/1.1", ua=BROWSER_UA),
    "garbage\n",
]


def test_cli_filters_log_and_reports_summary(ranges, tmp_path, monkeypatch, capsys):
    log = write_log(tmp_path, *SAMPLE)
    code, out, err = run_main(vg, monkeypatch, capsys, "--log", str(log), "--cache-dir", str(ranges))
    assert code == 0
    assert out.splitlines() == [line.rstrip("\n") for line in SAMPLE[:4]]
    assert "accepted (verified):            4" in err
    assert "rejected (UA spoofed):          1" in err
    assert "rejected (wrong UA):            1" in err
    assert "unparseable:                    1" in err


def test_cli_strict_mode_drops_other_crawlers(ranges, tmp_path, monkeypatch, capsys):
    log = write_log(tmp_path, *SAMPLE)
    code, out, _ = run_main(vg, monkeypatch, capsys, "--log", str(log), "--cache-dir", str(ranges),
                            "--strict-googlebot")
    assert code == 0
    assert out.splitlines() == [line.rstrip("\n") for line in SAMPLE[:2]]


def test_cli_ua_field_matches_default_parsing(ranges, tmp_path, monkeypatch, capsys):
    log = write_log(tmp_path, *SAMPLE)
    _, out, _ = run_main(vg, monkeypatch, capsys, "--log", str(log), "--cache-dir", str(ranges),
                         "--ua-field", "12")
    assert len(out.splitlines()) == 4


def test_cli_output_file_and_summary_only(ranges, tmp_path, monkeypatch, capsys):
    log = write_log(tmp_path, *SAMPLE)
    dest = tmp_path / "verified.log"
    code, out, _ = run_main(vg, monkeypatch, capsys, "--log", str(log), "--cache-dir", str(ranges),
                            "--output", str(dest))
    assert (code, out) == (0, "")
    assert len(dest.read_text().splitlines()) == 4
    code, out, err = run_main(vg, monkeypatch, capsys, "--log", str(log), "--cache-dir", str(ranges),
                              "--summary-only")
    assert (code, out) == (0, "")
    assert "verification summary" in err


def test_cli_reads_gzip_without_gz_extension(ranges, tmp_path, monkeypatch, capsys):
    log = tmp_path / "access.log.1"
    log.write_bytes(gzip.compress("".join(SAMPLE).encode()))
    code, out, _ = run_main(vg, monkeypatch, capsys, "--log", str(log), "--cache-dir", str(ranges))
    assert code == 0
    assert len(out.splitlines()) == 4


def test_cli_missing_log_exits_2_without_fetching(ranges, range_server, tmp_path, monkeypatch, capsys):
    code, out, err = run_main(vg, monkeypatch, capsys, "--log", str(tmp_path / "nope.log"),
                              "--cache-dir", str(ranges))
    assert (code, out) == (2, "")
    assert "cannot read" in err
    assert "Traceback" not in err
    assert range_server.requests == []


def test_cli_unfetchable_ranges_exit_2(ranges, range_server, tmp_path, monkeypatch, capsys):
    range_server.status = 503
    log = write_log(tmp_path, *SAMPLE)
    code, out, err = run_main(vg, monkeypatch, capsys, "--log", str(log), "--cache-dir", str(ranges))
    assert code == 2
    assert out == ""
    assert "could not fetch" in err


def test_cli_truncated_gzip_exits_2(ranges, tmp_path, monkeypatch, capsys):
    log = tmp_path / "access.log.gz"
    log.write_bytes(gzip.compress("".join(SAMPLE * 50).encode())[:-20])
    code, _, err = run_main(vg, monkeypatch, capsys, "--log", str(log), "--cache-dir", str(ranges),
                            "--summary-only")
    assert code == 2
    assert "cannot read" in err


def test_cli_unwritable_output_exits_2(ranges, tmp_path, monkeypatch, capsys):
    log = write_log(tmp_path, *SAMPLE)
    code, _, err = run_main(vg, monkeypatch, capsys, "--log", str(log), "--cache-dir", str(ranges),
                            "--output", str(tmp_path / "missing-dir" / "out.log"))
    assert code == 2
    assert "cannot write" in err


@pytest.mark.parametrize("flag", ["--ip-field", "--ua-field"])
@pytest.mark.parametrize("value", ["0", "x"])
def test_cli_rejects_bad_field_numbers(flag, value, tmp_path, monkeypatch, capsys):
    code, _, err = run_main(vg, monkeypatch, capsys, "--log", str(tmp_path / "a.log"), flag, value)
    assert code == 2
    assert flag in err
