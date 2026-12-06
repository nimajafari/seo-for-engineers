"""Tests for crawl-waste-analyzer.py."""

from __future__ import annotations

import gzip
import json
from types import SimpleNamespace

import pytest
from conftest import combined, load_script, run_main

cwa = load_script("crawl-waste-analyzer.py", "crawl_waste_analyzer")


def args(log, **overrides):
    defaults = dict(
        log=str(log), top_patterns=50, top_parameters=50, soft_404_threshold=1024,
        status_field=9, url_field=7, size_field=10, rtime_field=None,
    )
    return SimpleNamespace(**{**defaults, **overrides})


def write_log(tmp_path, *lines, name="verified.log"):
    path = tmp_path / name
    path.write_text("".join(lines))
    return path


def hit_tuple(hit):
    return hit.status, hit.url, hit.size, hit.rtime


# ---------------------------------------------------------------- parsing


def test_parse_line_combined_defaults():
    hit = cwa.parse_line(combined(request="GET /a?b=1 HTTP/1.1", status=404, size=512), 9, 7, 10, None)
    assert hit_tuple(hit) == (404, "/a?b=1", 512, None)


def test_response_time_after_the_user_agent_is_read_from_the_end():
    # The UA has a varying number of spaces, so a field appended after
    # it has no fixed position from the start: -1 is the last field.
    hit = cwa.parse_line(combined(rtime="0.250"), 9, 7, 10, -1)
    assert hit.rtime == 0.25


def test_clf_dash_size_is_zero_bytes():
    assert cwa.parse_line(combined(size="-"), 9, 7, 10, None).size == 0


def test_missing_size_field_keeps_the_hit():
    line = '66.249.66.1 - - [05/Dec/2026:10:00:00 +0000] "GET /a HTTP/1.1" 200\n'
    hit = cwa.parse_line(line, 9, 7, 10, None)
    assert (hit.status, hit.size) == (200, None)


def test_escaped_quote_in_ua_does_not_hide_the_request():
    hit = cwa.parse_line(combined(ua=r'Mozilla/5.0 \"x\" Googlebot/2.1'), 9, 7, 10, None)
    assert hit.url == "/"


def test_unparseable_lines():
    assert cwa.parse_line("garbage\n", 9, 7, 10, None) is None
    assert cwa.parse_line(combined(status="abc"), 9, 7, 10, None) is None


@pytest.mark.parametrize(("url", "pattern", "params"), [
    ("/products/widget?utm_source=x&color=red", "/products/widget", ["utm_source", "color"]),
    ("//products/widget?a=1", "//products/widget", ["a"]),
    ("/a#frag", "/a", []),
    ("https://www.example.com/x?y=1", "/x", ["y"]),
    ("/?flag", "/", ["flag"]),
])
def test_url_pattern_and_parameters(url, pattern, params):
    assert cwa.url_pattern(url) == pattern
    assert cwa.parameters(url) == params


@pytest.mark.parametrize(("url", "asset"), [
    ("/static/app.css", True), ("/_next/data/x.json", True), ("/img/a.webp?v=2", True),
    ("/products/widget", False), ("/blog/css-tips", False),
])
def test_is_asset(url, asset):
    assert cwa.is_asset(url) is asset


@pytest.mark.parametrize(("status", "bucket"), [
    (200, "200"), (204, "2xx_other"), (301, "3xx"), (304, "304"), (404, "404"),
    (410, "410"), (429, "4xx_other"), (503, "5xx"), (999, "other"),
])
def test_status_bucket(status, bucket):
    assert cwa.status_bucket(status) == bucket


def test_percentile():
    assert cwa.percentile([], 50) is None
    assert cwa.percentile([3, 1, 2], 50) == 2
    assert cwa.percentile([1, 2], 50) == 1.5


# --------------------------------------------------------------- analysis


def test_soft_404_candidates_are_one_entry_per_url(tmp_path):
    log = write_log(
        tmp_path,
        *[combined(request="GET /search?q=x HTTP/1.1", size=300)] * 5,
        combined(request="GET /category/empty HTTP/1.1", size=0),
        combined(request="HEAD /head-only HTTP/1.1", size=0),
        combined(request="GET /big HTTP/1.1", size=5000),
        combined(request="GET /gone HTTP/1.1", status=404, size=10),
    )
    report = cwa.analyze(args(log))
    assert report["soft_404_candidates"] == [
        {"url": "/category/empty", "size": 0, "hits": 1},
        {"url": "/search?q=x", "size": 300, "hits": 5},
    ]
    assert report["totals"]["soft_404_candidate_urls"] == 2


def test_soft_404_total_counts_past_the_report_cap(tmp_path):
    log = write_log(tmp_path, *[combined(request=f"GET /p{i} HTTP/1.1", size=10) for i in range(250)])
    report = cwa.analyze(args(log))
    assert len(report["soft_404_candidates"]) == 200
    assert report["totals"]["soft_404_candidate_urls"] == 250


def test_patterns_redirects_and_response_times(tmp_path):
    log = write_log(
        tmp_path,
        combined(request="GET /a?x=1 HTTP/1.1", rtime="0.1"),
        combined(request="GET /a?x=2 HTTP/1.1", status=301, rtime="0.3"),
        combined(request="GET /b HTTP/1.1", rtime="0.5"),
    )
    report = cwa.analyze(args(log, rtime_field=-1))
    top = report["top_patterns"][0]
    assert (top["pattern"], top["requests"], top["redirect_ratio"]) == ("/a", 2, 0.5)
    assert top["ttfb_p50"] == pytest.approx(0.2)
    assert report["ttfb_site"]["p50"] == pytest.approx(0.3)
    assert report["top_parameters"] == [{"parameter": "x", "count": 2}]
    assert report["status_distribution"]["3xx"]["count"] == 1


# -------------------------------------------------------------------- CLI


def test_cli_writes_json_and_summary(tmp_path, monkeypatch, capsys):
    log = write_log(tmp_path, combined(), combined(request="GET /static/app.js HTTP/1.1"))
    code, out, err = run_main(cwa, monkeypatch, capsys, "--log", str(log), "--rtime-field", "-1")
    assert code == 0
    report = json.loads(out)
    assert report["totals"]["requests"] == 2
    assert report["asset_share"]["requests"] == 1
    assert "crawl-waste summary" in err
    assert "site response time" in err


def test_cli_output_file(tmp_path, monkeypatch, capsys):
    log = write_log(tmp_path, combined())
    dest = tmp_path / "report.json"
    code, out, _ = run_main(cwa, monkeypatch, capsys, "--log", str(log), "--output", str(dest))
    assert (code, out) == (0, "")
    assert json.loads(dest.read_text())["totals"]["requests"] == 1


def test_cli_unwritable_output_exits_2(tmp_path, monkeypatch, capsys):
    log = write_log(tmp_path, combined())
    code, _, err = run_main(cwa, monkeypatch, capsys, "--log", str(log),
                            "--output", str(tmp_path / "missing-dir" / "report.json"))
    assert code == 2
    assert "cannot write" in err


def test_cli_reads_gzip_without_gz_extension(tmp_path, monkeypatch, capsys):
    log = tmp_path / "verified.log.1"
    log.write_bytes(gzip.compress(combined().encode()))
    code, out, _ = run_main(cwa, monkeypatch, capsys, "--log", str(log))
    assert code == 0
    assert json.loads(out)["totals"]["requests"] == 1


def test_cli_warns_when_nothing_parses(tmp_path, monkeypatch, capsys):
    log = write_log(tmp_path, combined())
    code, _, err = run_main(cwa, monkeypatch, capsys, "--log", str(log), "--status-field", "5")
    assert code == 0
    assert "no line could be parsed" in err


def test_cli_missing_log_exits_2(tmp_path, monkeypatch, capsys):
    code, out, err = run_main(cwa, monkeypatch, capsys, "--log", str(tmp_path / "nope.log"))
    assert (code, out) == (2, "")
    assert "cannot read" in err
    assert "Traceback" not in err


@pytest.mark.parametrize("argv", [
    ["--status-field", "0"], ["--size-field", "x"], ["--rtime-field", "0"],
    ["--top-patterns", "-1"], ["--top-parameters", "x"], ["--soft-404-threshold", "-5"],
])
def test_cli_rejects_bad_numbers(argv, tmp_path, monkeypatch, capsys):
    log = write_log(tmp_path, combined())
    code, _, err = run_main(cwa, monkeypatch, capsys, "--log", str(log), *argv)
    assert code == 2
    assert argv[0] in err
