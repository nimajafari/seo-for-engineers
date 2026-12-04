"""Tests for sitemap-freshness-monitor.py. Pages are served from a
local HTTP server (conftest.site) and state goes to tmp_path."""

from __future__ import annotations

import json

import pytest
from conftest import closed_port_url, load_script, page, run_main, sitemapindex, urlset

mon = load_script("sitemap-freshness-monitor.py", "sitemap_freshness_monitor")


def checks(report):
    return sorted(f"{f['severity']}:{f['check']}" for f in report["findings"])


@pytest.fixture
def monitor(site, tmp_path, monkeypatch, capsys):
    """Publish the sitemap with the given entries, run the monitor
    against the same state file, and return (exit code, report)."""
    state = tmp_path / "state.json"

    def go(*entries, extra=()):
        site.xml("/sitemap.xml", urlset(*entries))
        return run_main(mon, monkeypatch, capsys, "--sitemap", site.url("/sitemap.xml"),
                        "--state-file", str(state), *extra)

    go.state = state
    return go


# Text extraction -------------------------------------------------------------------

def text(body, selector=None):
    return mon.extract_visible_text(body.encode(), selector)


def test_text_after_a_stripped_element_is_kept():
    assert text("<main><p>Price <script>x()</script>99 dollars</p></main>") == "Price 99 dollars"


def test_consecutive_stripped_elements_are_all_removed():
    body = "<main>A<script>1</script><script>2</script><style>s</style>B<noscript>n</noscript>C</main>"
    assert text(body) == "ABC"


def test_prefers_main_then_article_then_body():
    assert text("<body><div>side</div><main>m</main></body>") == "m"
    assert text("<body><div>side</div><article>a</article></body>") == "a"
    assert text("<body><nav>menu</nav><div>d</div><footer>f</footer></body>") == "d"


@pytest.mark.parametrize("selector, expected", [
    ("article.post", "post"),
    ("//article[@class='post']", "post"),
    ("//article/text()", ""),
    ("section", ""),
])
def test_selectors(selector, expected):
    body = "<body><main>m <article class='post'>post</article></main></body>"
    assert text(body, selector) == expected


@pytest.mark.parametrize("selector", ["p[", "p:nosuch", "//p[", "(//p"])
def test_invalid_selector_is_a_usage_error(monkeypatch, capsys, selector):
    code, _ = run_main(mon, monkeypatch, capsys, "--sitemap", "https://e.com/s.xml", "--selector", selector)
    assert code == 2


# Comparing with the previous run ----------------------------------------------------

def compare(prior_lastmod, lastmod, prior_hash="h1", current_hash="h1"):
    report = mon.Report()
    entry = {"loc": "https://e.com/a", "lastmod": lastmod}
    mon.compare_against_state(entry, {"lastmod": prior_lastmod, "content_hash": prior_hash}, current_hash, report)
    return [f.check for f in report.findings]


@pytest.mark.parametrize("prior, now, prior_hash, current_hash, expected", [
    ("2026-11-01", "2026-11-02", "h1", "h1", ["overactive_lastmod"]),
    ("2026-11-01", "2026-11-01", "h1", "h2", ["stale_lastmod"]),
    ("2026-11-01", "2026-11-02", "h1", "h2", []),
    ("2026-11-01", "2026-11-01", "h1", "h1", []),
    (None, "2026-11-02", "h1", "h1", ["overactive_lastmod"]),
    ("2026-11-02", "2026-11-01", "h1", "h1", ["lastmod_regressed"]),
    ("2026-11-02", "2026-11-01", "h1", "h2", ["lastmod_regressed", "stale_lastmod"]),
    ("2026-11-01T10:00+00:00", "2026-11-01T11:00+01:00", "h1", "h2", ["stale_lastmod"]),
])
def test_compare(prior, now, prior_hash, current_hash, expected):
    assert compare(prior, now, prior_hash, current_hash) == expected


# Runs against a site -------------------------------------------------------------------

def test_unchanged_site_has_no_findings(site, monitor):
    url = site.add("/a", page("v1"))
    assert monitor((url, "2026-11-01")) == (0, {"findings": []})
    assert monitor((url, "2026-11-01")) == (0, {"findings": []})


def test_overactive_and_stale(site, monitor):
    a, b = site.add("/a", page("a1")), site.add("/b", page("b1"))
    monitor((a, "2026-11-01"), (b, "2026-11-01"))
    site.add("/b", page("b2"))
    code, report = monitor((a, "2026-11-02"), (b, "2026-11-01"))
    assert checks(report) == ["warning:overactive_lastmod", "warning:stale_lastmod"]
    assert code == 0


def test_a_failed_fetch_keeps_the_previous_baseline(site, monitor):
    """The <lastmod> bump during the outage is still compared with the
    content from before it."""
    url = site.add("/a", page("v1"))
    monitor((url, "2026-11-01"))
    site.add("/a", "down", status=503)
    _, report = monitor((url, "2026-11-02"))
    assert checks(report) == ["warning:url_status"]
    site.add("/a", page("v1"))
    _, report = monitor((url, "2026-11-02"))
    assert checks(report) == ["warning:overactive_lastmod"]


def test_changing_the_selector_starts_a_new_baseline(site, monitor):
    url = site.add("/a", "<body><div>side</div><main>v1</main></body>")
    monitor((url, "2026-11-01"))
    _, report = monitor((url, "2026-11-01"), extra=("--selector", "body"))
    assert checks(report) == ["info:baseline_reset"]
    _, report = monitor((url, "2026-11-01"), extra=("--selector", "body"))
    assert report["findings"] == []


def test_state_from_the_old_extractor_is_rebaselined(site, monitor):
    url = site.add("/a", page("v1"))
    monitor.state.write_text(json.dumps({url: {"lastmod": "2026-11-01", "content_hash": "old"}}))
    _, report = monitor((url, "2026-11-01"))
    assert checks(report) == ["info:baseline_reset"]


def test_unsampled_urls_keep_their_state(site, monitor):
    a, b = site.add("/a", page("a")), site.add("/b", page("b"))
    monitor((a, "2026-11-01"), (b, "2026-11-01"))
    monitor((a, "2026-11-01"), (b, "2026-11-01"), extra=("--sample", "1"))
    assert set(json.loads(monitor.state.read_text())) == {a, b}


@pytest.mark.parametrize("content", ["{broken", "[]", '{"https://e.com/": "x"}', "\xff"])
def test_unreadable_state_stops_the_run_and_is_left_alone(site, monitor, content):
    url = site.add("/a", page())
    monitor.state.write_bytes(content.encode("latin-1"))
    code, report = monitor((url, "2026-11-01"))
    assert code == 2 and report is None
    assert monitor.state.read_bytes() == content.encode("latin-1")
    assert not [p for _, p in site.requests]


def test_save_state_leaves_no_temporary_files(tmp_path):
    path = tmp_path / "state.json"
    mon.save_state(str(path), {"u": {"content_hash": "h"}})
    assert json.loads(path.read_text()) == {"u": {"content_hash": "h"}}
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


# Sitemap problems ------------------------------------------------------------------------

def test_lastmod_validation(site, monitor):
    a, b, c = (site.add(p, page(p)) for p in ("/a", "/b", "/c"))
    code, report = monitor((a, "2026-11-01T10:30+00:00"), (b, "2026-02-30"), c)
    assert sorted((f["check"], f["target_url"]) for f in report["findings"]) == [
        ("lastmod_format", b), ("lastmod_missing", c),
    ]
    assert code == 1


def test_sitemap_index_loop_is_fetched_once(site, monitor, tmp_path, monkeypatch, capsys):
    url = site.add("/a", page())
    site.xml("/index.xml", sitemapindex(site.url("/one.xml"), site.url("/index.xml")))
    site.xml("/one.xml", urlset((url, "2026-11-01")))
    code, report = run_main(mon, monkeypatch, capsys, "--sitemap", site.url("/index.xml"),
                            "--state-file", str(tmp_path / "s.json"))
    assert report["findings"] == [] and code == 0
    assert [p for _, p in site.requests].count("/index.xml") == 1


def test_html_page_instead_of_a_sitemap(site, tmp_path, monkeypatch, capsys):
    site.xml("/sitemap.xml", "<html><body>404</body></html>")
    code, report = run_main(mon, monkeypatch, capsys, "--sitemap", site.url("/sitemap.xml"),
                            "--state-file", str(tmp_path / "s.json"))
    assert checks(report) == ["error:not_a_sitemap"]
    assert code == 1


def test_unreachable_url_is_unverified(monitor):
    code, report = monitor((closed_port_url("/a"), "2026-11-01"))
    assert checks(report) == ["unverified:url_fetch"]
    assert code == 2


@pytest.mark.parametrize("argv", [
    [],
    ["--sitemap", "sitemap.xml"],
    ["--sitemap", "https://e.com/s.xml", "--sample", "-1"],
])
def test_usage_errors_exit_two(monkeypatch, capsys, argv):
    code, _ = run_main(mon, monkeypatch, capsys, *argv)
    assert code == 2
