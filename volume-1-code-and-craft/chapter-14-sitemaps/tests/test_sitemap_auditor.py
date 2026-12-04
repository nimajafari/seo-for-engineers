"""Tests for sitemap-auditor.py. Sitemaps and pages are served from a
local HTTP server (conftest.site); nothing touches the network."""

from __future__ import annotations

import gzip
from datetime import UTC, datetime

import pytest
from conftest import closed_port_url, load_script, page, run_main, sitemapindex, urlset

aud = load_script("sitemap-auditor.py", "sitemap_auditor")

ALLOW_ALL = "User-agent: *\nDisallow:\n"


def audit(monkeypatch, capsys, sitemap_url, *extra):
    return run_main(aud, monkeypatch, capsys, "--sitemap", sitemap_url, *extra)


def checks(report, *, include_target=False):
    if include_target:
        return sorted((f["severity"], f["check"], f["target_url"]) for f in report["findings"])
    return sorted(f"{f['severity']}:{f['check']}" for f in report["findings"])


def healthy(site, path, **kw):
    """A 200 page whose canonical is itself."""
    url = site.url(path)
    return site.add(path, page(head=f'<link rel="canonical" href="{url}">'), **kw)


@pytest.fixture
def run(site, monkeypatch, capsys):
    site.add("/robots.txt", ALLOW_ALL, content_type="text/plain")

    def go(*entries, extra=(), path="/sitemap.xml"):
        site.xml(path, urlset(*entries))
        return audit(monkeypatch, capsys, site.url(path), *extra)

    return go


# <lastmod> ----------------------------------------------------------------------

@pytest.mark.parametrize("value", [
    "2026",
    "2026-11",
    "2026-11-01",
    "2026-11-01T10:30+00:00",
    "2026-11-01T10:30:15Z",
    "2026-11-01T10:30:15.123-05:00",
])
def test_valid_w3c_datetimes(value):
    assert aud.is_valid_lastmod(value)


@pytest.mark.parametrize("value", [
    "2026-02-30",
    "2026-13-01",
    "2026-11-01T10:30",
    "2026-11-01 10:30:00Z",
    "2026-11-01T25:00Z",
    "2026-11-01T10:30+05:60",
    "01/11/2026",
    "2026-11-01T10:30:00+0000",
])
def test_invalid_w3c_datetimes(value):
    assert not aud.is_valid_lastmod(value)


def test_lastmod_checks(site, run):
    code, report = run(
        (healthy(site, "/a"), "2026-02-30"),
        (healthy(site, "/b"), "2026-11-01T10:30+00:00"),
        (healthy(site, "/c"), "2999-01-01"),
    )
    assert checks(report, include_target=True) == [
        ("error", "lastmod_format", site.url("/a")),
        ("warning", "lastmod_in_future", site.url("/c")),
    ]
    assert code == 1


def _report_for(lastmods):
    report = aud.Report()
    entries = [{"loc": f"https://e.com/{i}", "lastmod": m} for i, m in enumerate(lastmods)]
    aud.check_lastmods(entries, "https://e.com/s.xml", report, now=datetime(2026, 12, 1, tzinfo=UTC))
    return [f.check for f in report.findings]


def test_identical_lastmods_on_more_than_ten_urls():
    assert _report_for(["2026-11-01T10:00:00Z"] * 11) == ["lastmod_distribution"]
    assert _report_for(["2026-11-01T10:00:00Z"] * 10) == []
    spread = [f"2026-11-{d:02d}" for d in range(1, 12)]
    assert _report_for(spread) == []


# Loading the sitemap -------------------------------------------------------------

def test_healthy_sitemap(site, run):
    code, report = run(healthy(site, "/a"), healthy(site, "/b/"))
    assert report["findings"] == []
    assert report["summary"] == {"sitemaps": 1, "urls": 2, "urls_checked": 2}
    assert code == 0


def test_html_page_instead_of_a_sitemap(site, monkeypatch, capsys):
    site.xml("/sitemap.xml", "<html><body><p>Not found</p></body></html>")
    code, report = audit(monkeypatch, capsys, site.url("/sitemap.xml"))
    assert checks(report) == ["error:not_a_sitemap"]
    assert code == 1


def test_wrong_namespace_is_reported_and_still_audited(site, run, monkeypatch, capsys):
    site.add("/robots.txt", ALLOW_ALL, content_type="text/plain")
    site.xml("/sitemap.xml", urlset(site.url("/missing"), ns="http://example.com/wrong"))
    code, report = audit(monkeypatch, capsys, site.url("/sitemap.xml"))
    assert checks(report) == ["error:http_status", "warning:sitemap_namespace"]
    assert code == 1


def test_empty_sitemap(run):
    code, report = run()
    assert checks(report) == ["warning:empty_sitemap"]
    assert code == 0


def test_gzipped_sitemap(site, monkeypatch, capsys):
    site.add("/robots.txt", ALLOW_ALL, content_type="text/plain")
    site.add("/sitemap.xml.gz", gzip.compress(urlset(healthy(site, "/a")).encode()),
             content_type="application/gzip")
    code, report = audit(monkeypatch, capsys, site.url("/sitemap.xml.gz"))
    assert report["findings"] == [] and report["summary"]["urls"] == 1
    assert code == 0


def test_truncated_gzip_is_a_finding_not_a_crash(site, monkeypatch, capsys):
    site.add("/sitemap.xml.gz", gzip.compress(urlset("https://e.com/").encode())[:-10],
             content_type="application/gzip")
    code, report = audit(monkeypatch, capsys, site.url("/sitemap.xml.gz"))
    assert checks(report) == ["error:gzip"]
    assert code == 1


def test_gunzip_stops_at_the_limit():
    bomb = gzip.compress(b"\0" * 10_000)
    assert aud.gunzip_limited(bomb, 1000) is None
    assert aud.gunzip_limited(bomb, 10_000) == b"\0" * 10_000
    with pytest.raises(ValueError):
        aud.gunzip_limited(b"\x1f\x8bnot gzip", 1000)


def test_wrong_content_type(site, monkeypatch, capsys):
    site.add("/sitemap.xml", urlset(), content_type="text/html")
    _, report = audit(monkeypatch, capsys, site.url("/sitemap.xml"))
    assert "warning:content_type" in checks(report)


def test_sitemap_http_error_is_an_error(site, monkeypatch, capsys):
    code, report = audit(monkeypatch, capsys, site.url("/nope.xml"))
    assert checks(report) == ["error:sitemap_fetch"]
    assert code == 1


def test_unreachable_sitemap_is_unverified(monkeypatch, capsys):
    code, report = audit(monkeypatch, capsys, closed_port_url("/sitemap.xml"))
    assert checks(report) == ["unverified:sitemap_fetch"]
    assert code == 2


def test_sitemap_index_follows_children_once(site, monkeypatch, capsys):
    site.add("/robots.txt", ALLOW_ALL, content_type="text/plain")
    index = site.url("/index.xml")
    site.xml("/index.xml", sitemapindex(site.url("/one.xml"), site.url("/nested.xml"), index))
    site.xml("/one.xml", urlset(healthy(site, "/a")))
    site.xml("/nested.xml", sitemapindex(site.url("/one.xml")))
    code, report = audit(monkeypatch, capsys, index)
    assert checks(report) == ["warning:nested_sitemap_index"]
    assert report["summary"] == {"sitemaps": 3, "urls": 1, "urls_checked": 1}
    assert [p for _, p in site.requests].count("/one.xml") == 1
    assert code == 0


def test_relative_loc_is_reported_without_a_fetch(site, run):
    code, report = run("/relative")
    assert checks(report) == ["error:invalid_loc"] and code == 1
    assert ("127.0.0.1", "/relative") not in site.requests


def test_sample_zero_skips_per_url_checks(site, run):
    code, report = run(site.url("/missing"), extra=("--sample", "0"))
    assert report["findings"] == [] and report["summary"]["urls_checked"] == 0
    assert ("127.0.0.1", "/missing") not in site.requests
    assert code == 0


# Redirects ------------------------------------------------------------------------

def test_relative_location_resolves_against_the_redirecting_host(site, run):
    """The second hop's Location is relative to localhost, not to the
    sitemap URL's host."""
    site.redirect("/r1", site.url("/r2", host="localhost"))
    site.redirect("/r2", "/final", host="localhost")
    site.add("/final", page(), host="localhost")
    code, report = run(site.url("/r1"))
    assert checks(report) == ["warning:redirect_chain"]
    assert code == 0


def test_one_redirect_is_allowed_by_default(site, run):
    site.redirect("/old", "/new")
    site.add("/new", page())
    code, report = run(site.url("/old"))
    assert report["findings"] == []
    code, report = run(site.url("/old"), extra=("--max-redirect-hops", "0"))
    assert checks(report) == ["warning:redirect_chain"] and code == 0


def test_redirect_loop(site, run):
    site.redirect("/x", "/y")
    site.redirect("/y", "/x")
    code, report = run(site.url("/x"))
    assert "error:redirect_loop" in checks(report)
    assert code == 1


@pytest.mark.parametrize("status", [404, 410, 500])
def test_error_status(site, run, status):
    site.add("/gone", "gone", status=status)
    code, report = run(site.url("/gone"))
    assert checks(report) == ["error:http_status"] and code == 1


def test_unreachable_url_is_unverified(run):
    code, report = run(closed_port_url("/page"))
    assert checks(report) == ["unverified:robots_fetch", "unverified:url_fetch"]
    assert code == 2


# noindex -------------------------------------------------------------------------

@pytest.mark.parametrize("meta", [
    '<meta name="robots" content="noindex">',
    '<meta content="noindex, follow" name="robots">',
    '<meta name="ROBOTS" content="NOINDEX">',
    '<meta name="googlebot" content="none">',
])
def test_meta_noindex(site, run, meta):
    site.add("/p", page(head=meta))
    _, report = run(site.url("/p"))
    assert checks(report) == ["error:noindex"]


@pytest.mark.parametrize("header, flagged", [
    ("noindex", True),
    ("none", True),
    ("googlebot: noindex", True),
    ("bingbot: noindex", False),
    ("max-snippet: 0, noindex", True),
    ("noarchive", False),
])
def test_x_robots_tag(site, run, header, flagged):
    site.add("/p", page(), headers=[("X-Robots-Tag", header)])
    _, report = run(site.url("/p"))
    assert (checks(report) == ["error:noindex"]) is flagged


def test_non_html_body_is_not_scanned_for_meta_tags(site, run):
    site.add("/doc.pdf", b'%PDF-1.7 <meta name="robots" content="noindex">', content_type="application/pdf")
    _, report = run(site.url("/doc.pdf"))
    assert report["findings"] == []


def test_meta_noindex_inside_a_script_is_ignored(site, run):
    site.add("/p", page(main='<script>var s = \'<meta name="robots" content="noindex">\';</script>'))
    _, report = run(site.url("/p"))
    assert report["findings"] == []


# Canonicals ----------------------------------------------------------------------

@pytest.mark.parametrize("head, problem", [
    ('<link rel="canonical" href="/elsewhere">', "warning:canonical_mismatch"),
    ('<link href="/p/" rel="canonical">', "warning:canonical_mismatch"),
    ('<link rel="canonical" href="/p">', None),
    ('<link rel="canonical" href="HTTP://127.0.0.1:{port}/p#top">', None),
    ('<base href="/sub/"><link rel="canonical" href="../p">', None),
    ('<link rel="canonical" href="/p"><link rel="canonical" href="/q">', "warning:multiple_canonicals"),
])
def test_canonical(site, run, head, problem):
    site.add("/p", page(head=head.format(port=site.port)))
    _, report = run(site.url("/p"))
    assert checks(report) == ([problem] if problem else [])


def test_canonical_link_header(site, run):
    site.add("/doc.pdf", b"%PDF", content_type="application/pdf",
             headers=[("Link", '</other.pdf>; rel="canonical"')])
    _, report = run(site.url("/doc.pdf"))
    assert checks(report) == ["warning:canonical_mismatch"]


@pytest.mark.parametrize("form, path, flagged", [
    ("trailing_slash", "/a", True),
    ("trailing_slash", "/a/", False),
    ("trailing_slash", "/file.pdf", False),
    ("no_trailing_slash", "/a/", True),
    ("no_trailing_slash", "/", False),
    ("any", "/a/", False),
])
def test_url_form(form, path, flagged):
    assert (aud.form_problem(f"https://e.com{path}", form) is not None) is flagged


def test_same_url():
    assert aud.same_url("https://E.com:443/a?x=1", "https://e.com/a?x=1#f")
    assert aud.same_url("https://e.com", "https://e.com/")
    assert not aud.same_url("https://e.com/a", "https://e.com/a/")
    assert not aud.same_url("http://e.com/a", "https://e.com/a")


# robots.txt ------------------------------------------------------------------------

@pytest.mark.parametrize("robots, path, allowed", [
    ("User-agent: *\nDisallow: /\nAllow: /ok\n", "/ok-page", True),
    ("User-agent: *\nAllow: /\nDisallow: /secret\n", "/secret/x", False),
    ("User-agent: *\nDisallow: /a\nAllow: /a/b\n", "/a/b/c", True),
    ("User-agent: *\nAllow: /page\nDisallow: /page\n", "/page", True),
    ("User-agent: *\nDisallow: /*.pdf$\n", "/files/a.pdf", False),
    ("User-agent: *\nDisallow: /*.pdf$\n", "/files/a.pdf?x=1", True),
    ("User-agent: *\nDisallow: /*?sort=\n", "/list?sort=price", False),
    ("User-agent: *\nDisallow: /private\n\nUser-agent: Googlebot\nAllow: /\n", "/private/a", True),
    ("User-agent: *\nDisallow: /\n\nUser-agent: Googlebot-News\nAllow: /\n", "/a", False),
    ("User-agent: bingbot\nUser-agent: googlebot\nDisallow: /x\n", "/x", False),
    ("User-agent: *\nDisallow: /a\n\nUser-agent: *\nDisallow: /b\n", "/b", False),
    ("User-agent: *\nDisallow:\n", "/anything", True),
    ("User-agent: *\nDisallow: /café\n", "/caf%C3%A9", False),
    ("User-agent: *\nDisallow: /\n", "/robots.txt", True),
    ("# no groups\nSitemap: https://e.com/s.xml\n", "/a", True),
])
def test_robots_matching(robots, path, allowed):
    assert aud.robots_allows(aud.parse_robots(robots), "https://e.com" + path) is allowed


def test_robots_disallow_finding(site, run):
    site.add("/robots.txt", "User-agent: *\nDisallow: /blocked\n", content_type="text/plain")
    _, report = run(healthy(site, "/blocked"), healthy(site, "/open"))
    assert checks(report, include_target=True) == [("error", "robots_disallow", site.url("/blocked"))]


@pytest.mark.parametrize("status", [401, 403, 404])
def test_robots_4xx_means_no_restrictions(site, run, status):
    site.add("/robots.txt", "forbidden", status=status)
    _, report = run(healthy(site, "/a"))
    assert report["findings"] == []


def test_robots_5xx_is_reported_once(site, run):
    site.add("/robots.txt", "down", status=503)
    code, report = run(healthy(site, "/a"), healthy(site, "/b"))
    assert checks(report) == ["error:robots_unavailable"] and code == 1
    assert [p for _, p in site.requests].count("/robots.txt") == 1


def test_robots_is_read_from_each_urls_own_origin(site, run):
    site.add("/robots.txt", "User-agent: *\nDisallow: /\n", content_type="text/plain", host="localhost")
    other = site.add("/a", page(), host="localhost")
    _, report = run(healthy(site, "/a"), other)
    robots = [(f["check"], f["target_url"]) for f in report["findings"] if f["check"].startswith("robots")]
    assert robots == [("robots_disallow", other)]


# Staging hosts -------------------------------------------------------------------

@pytest.mark.parametrize("url, staging", [
    ("https://staging.example.com/", True),
    ("https://api-dev.example.com/", True),
    ("https://preview.shop.example.co.uk/", True),
    ("https://site.local/", True),
    ("https://example.test/", True),
    ("https://mysite.dev/", False),
    ("https://dev.to/post", False),
    ("https://www.local-news.com/", False),
    ("https://developer.example.com/", False),
    ("https://www.example.com/", False),
])
def test_looks_like_staging(url, staging):
    assert aud.looks_like_staging(url) is staging


# Command line ------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [
    [],
    ["--sitemap", "sitemap.xml"],
    ["--sitemap", "https://e.com/s.xml", "--sample", "-1"],
    ["--sitemap", "https://e.com/s.xml", "--max-redirect-hops", "-1"],
    ["--sitemap", "https://e.com/s.xml", "--canonical-form", "lower"],
])
def test_usage_errors_exit_two(monkeypatch, capsys, argv):
    code, _ = run_main(aud, monkeypatch, capsys, *argv)
    assert code == 2


def test_output_file(site, run, tmp_path):
    out = tmp_path / "report.json"
    code, printed = run(healthy(site, "/a"), extra=("--output", str(out)))
    assert printed is None and code == 0
    assert '"findings": []' in out.read_text()
