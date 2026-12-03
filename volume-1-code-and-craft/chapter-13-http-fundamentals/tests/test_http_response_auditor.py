"""Tests for http-response-auditor.py. Page checks run on hand-built
responses; redirects, sitemaps, and conditional requests use a local
HTTP server, so nothing touches the network."""

from __future__ import annotations

import gzip
import json
import sys

import pytest
import requests
from conftest import load_script
from requests.structures import CaseInsensitiveDict

audit = load_script("http-response-auditor.py", "http_response_auditor")

SM = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'
HTML = "text/html; charset=utf-8"
FILLER = "<p>" + "content " * 1200 + "</p>"


def response(url="https://e.com/page", body="", status=200, **headers) -> requests.Response:
    r = requests.Response()
    r.url = url
    r.status_code = status
    r.headers = CaseInsensitiveDict({"Content-Type": HTML, **{k.replace("_", "-"): v for k, v in headers.items()}})
    r._content = body.encode() if isinstance(body, str) else body
    r.encoding = "utf-8"
    return r


def rules(found) -> list[str]:
    return [i["rule"] for i in found]


def urlset(*locs: str) -> str:
    return f"<urlset {SM}>" + "".join(f"<url><loc>{u}</loc></url>" for u in locs) + "</urlset>"


# Robots directives ----------------------------------------------------------

@pytest.mark.parametrize("value, noindex", [
    ("noindex", True),
    ("NONE", True),
    ("noindex, nofollow", True),
    ("googlebot: noindex", True),
    ("googlebot: nofollow, noindex", True),
    ("bingbot: noindex", False),
    ("bingbot: noindex, googlebot: nofollow", False),
    ("unavailable_after: 25 Jun 2030 15:00:00 PST", False),
    ("max-snippet: 20, noindex", True),
    ("nofollow", False),
    ("", False),
])
def test_x_robots_noindex(value, noindex):
    assert audit.x_robots_noindex(value) is noindex


@pytest.mark.parametrize("meta, flagged", [
    ('<meta name="robots" content="noindex">', True),
    ('<meta name="robots" content="none">', True),
    ('<meta name="ROBOTS" content="NOINDEX, follow">', True),
    ('<meta name="googlebot" content="noindex">', True),
    ('<meta name="bingbot" content="noindex">', False),
    ('<meta name="robots" content="index, follow">', False),
    ('<meta name="robots" content="noimageindex">', False),
])
def test_meta_robots(meta, flagged):
    found = audit.check_robots_directives("u", response(body=f"<html><head>{meta}</head><body></body></html>"))
    assert (rules(found) == ["noindex_in_meta_tag"]) is flagged


def test_x_robots_header_none():
    assert rules(audit.check_robots_directives("u", response(body="<p>x</p>", X_Robots_Tag="none"))) == [
        "noindex_in_response_header"
    ]


# Mixed content ------------------------------------------------------------------

def mixed(body: str, url="https://e.com/page"):
    return rules(audit.check_mixed_content("u", response(url=url, body=f"<html><head></head><body>{body}</body></html>")))


@pytest.mark.parametrize("markup", [
    '<img src="http://cdn.e.com/a.png">',
    '<IMG SRC="HTTP://cdn.e.com/a.png">',
    '<img src="/a.png" srcset="/a.png 1x, http://cdn.e.com/a@2x.png 2x">',
    '<script src="http://cdn.e.com/app.js"></script>',
    '<link rel="stylesheet" href="http://cdn.e.com/app.css">',
    '<link rel="Shortcut Icon" href="http://e.com/favicon.ico">',
    '<object data="http://e.com/x.swf"></object>',
])
def test_mixed_content_found(markup):
    assert mixed(markup) == ["mixed_content_on_https"]


@pytest.mark.parametrize("markup", [
    '<link rel="canonical" href="http://e.com/page">',
    '<link rel="alternate" hreflang="de" href="http://e.com/de/">',
    '<a href="http://other.example/">link</a>',
    '<img src="//cdn.e.com/a.png">',
    '<img src="/a.png">',
])
def test_references_and_relative_urls_are_not_mixed_content(markup):
    assert mixed(markup) == []


def test_mixed_content_uses_the_final_url():
    assert mixed('<img src="http://cdn/a.png">', url="http://e.com/page") == []
    assert mixed('<img src="http://cdn/a.png">', url="https://e.com/page") == ["mixed_content_on_https"]


def test_insecure_form_action_is_a_warning():
    assert mixed('<form action="http://e.com/login"></form>') == ["insecure_form_action"]


# Canonical signals ---------------------------------------------------------------

def canon(head: str, link_header: str | None = None, url="https://e.com/a/page"):
    headers = {"Link": link_header} if link_header else {}
    return rules(audit.check_canonical_conflict("u", response(url=url, body=f"<html><head>{head}</head></html>", **headers)))


def test_matching_header_and_html_canonicals():
    assert canon('<link rel="canonical" href="https://e.com/a/page">', '<https://e.com/a/page>; rel="canonical"') == []


def test_conflicting_header_and_html_canonicals():
    assert canon('<link rel="canonical" href="/other">', '<https://e.com/a/page>; rel="canonical"') == [
        "canonical_signal_conflict"
    ]


def test_relative_canonicals_resolve_against_the_final_url_and_base():
    assert canon('<link rel="canonical" href="page">', '</a/page>; rel=canonical') == []
    assert canon('<base href="https://e.com/a/"><link rel="Canonical" href="page">', "<https://e.com/a/page>; rel=canonical",
                 url="https://e.com/elsewhere") == []


def test_link_header_with_commas_and_other_rels():
    header = '<https://e.com/x?a=1,2>; rel="preload", <https://e.com/a/page>; rel="canonical"'
    assert canon('<link rel="canonical" href="https://e.com/a/page">', header) == []


def test_multiple_html_canonicals():
    assert canon('<link rel="canonical" href="/a"><link rel="canonical" href="/b">') == ["multiple_canonicals"]


# Status and content type ----------------------------------------------------------

@pytest.mark.parametrize("status, expected", [
    (404, ["sitemap_url_returns_404"]),
    (410, ["sitemap_url_client_error"]),
    (403, ["sitemap_url_client_error"]),
    (503, ["server_error"]),
    (200, []),
])
def test_check_status(status, expected):
    assert rules(audit.check_status("u", response(status=status), declared_in_sitemap=True)) == expected


def test_content_type_uses_the_final_path():
    r = response(url="https://e.com/sitemap.xml", Content_Type="text/html")
    assert rules(audit.check_content_type("https://e.com/old-sitemap", r)) == ["sitemap_wrong_content_type"]


# Redirects (local server) ------------------------------------------------------------

def test_one_redirect_to_a_404_is_not_a_long_chain(site):
    start = site.redirect("/old", "/missing")
    found = audit.audit_url(start, declared_in_sitemap=True, max_redirect_hops=1, skip_conditional=True)
    assert sorted(rules(found)) == ["sitemap_url_redirects", "sitemap_url_returns_404"]


def test_two_redirects_exceed_the_default(site):
    site.add("/c", FILLER)
    start = site.redirect("/a", "/b")
    site.redirect("/b", "/c")
    found = audit.audit_url(start, declared_in_sitemap=False, max_redirect_hops=1, skip_conditional=True)
    assert rules(found) == ["redirect_chain_too_long"]


def test_redirect_loop_is_named(site):
    site.redirect("/a", "/b")
    site.redirect("/b", "/a")
    found = audit.audit_url(site.url("/a"), declared_in_sitemap=False, max_redirect_hops=5, skip_conditional=True)
    assert rules(found) == ["redirect_loop"]


def test_redirect_without_location(site):
    site.add("/a", status=302)
    found = audit.audit_url(site.url("/a"), declared_in_sitemap=False, max_redirect_hops=1, skip_conditional=True)
    assert rules(found) == ["redirect_without_location"]


def test_unreachable_url_is_unverified():
    found = audit.audit_url("http://127.0.0.1:9/x", declared_in_sitemap=False, max_redirect_hops=1, skip_conditional=True)
    assert [(i["severity"], i["rule"]) for i in found] == [("unverified", "fetch_failed")]


@pytest.mark.parametrize("status", [302, 303, 307])
def test_temporary_redirect_for_trailing_slash(status):
    chain = [{"url": "https://e.com/a/", "status": status, "location": "https://e.com/a"}, {"url": "https://e.com/a", "status": 200}]
    assert rules(audit.check_redirect_types(chain)) == ["wrong_redirect_type_trailing_slash"]


def test_relative_location_is_resolved_before_comparing(site):
    site.add("/a", FILLER)
    site.redirect("/a/", "/a", status=302)
    chain, final = audit.follow_redirects_manually(site.url("/a/"))
    assert chain[0]["location"] == site.url("/a") and final.status_code == 200
    assert rules(audit.check_redirect_types(chain)) == ["wrong_redirect_type_trailing_slash"]


def test_http_to_https_and_www_with_307():
    chain = [{"url": "http://e.com/", "status": 307, "location": "https://www.e.com/"}]
    assert sorted(rules(audit.check_redirect_types(chain))) == [
        "wrong_redirect_type_http_to_https", "wrong_redirect_type_www_normalization",
    ]
    assert audit.check_redirect_types([{**chain[0], "status": 301}]) == []


# Conditional requests (local server) ------------------------------------------------------

def test_conditional_request_honoured(site):
    url = site.add("/p", FILLER, etag='"v1"')
    found = audit.audit_url(url, declared_in_sitemap=False, max_redirect_hops=1, skip_conditional=False)
    assert found == []
    assert site.requests[-1] == ("GET", "/p")


def test_conditional_request_ignored(site):
    url = site.add("/p", FILLER, headers=[("ETag", '"v1"')])
    found = audit.audit_url(url, declared_in_sitemap=False, max_redirect_hops=1, skip_conditional=False)
    assert rules(found) == ["conditional_request_not_honored"]


# Sitemaps -----------------------------------------------------------------------------------

def test_gzipped_and_namespace_free_sitemaps(site, tmp_path):
    url = site.add("/s.xml.gz", gzip.compress(urlset("https://e.com/a").encode()))
    assert audit.parse_sitemap_urls(url) == ["https://e.com/a"]
    path = tmp_path / "s.xml"
    path.write_text("<urlset><url><loc>https://e.com/b</loc></url></urlset>")
    assert audit.parse_sitemap_urls(str(path)) == ["https://e.com/b"]


@pytest.mark.parametrize("body", [None, "<html>no</html>", "<urlset"])
def test_unreadable_sitemap_raises(site, body):
    if body is not None:
        site.add("/s.xml", body)
    with pytest.raises(audit.InputError):
        audit.parse_sitemap_urls(site.url("/s.xml"))


# main() --------------------------------------------------------------------------------------

def run_main(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["http-response-auditor.py", *argv])
    code = audit.main()
    return code, capsys.readouterr()


def test_main_clean_sitemap_exits_zero(site, monkeypatch, capsys):
    page = site.add("/p", FILLER, etag='"v1"')
    code, out = run_main(monkeypatch, capsys, "--sitemap", site.add("/s.xml", urlset(page)))
    assert code == 0 and json.loads(out.out)["urls_audited"] == 1


def test_main_errors_exit_one(site, monkeypatch, capsys):
    code, _ = run_main(monkeypatch, capsys, "--sitemap", site.add("/s.xml", urlset(site.url("/gone"))), "--skip-conditional")
    assert code == 1


def test_main_missing_sitemap_exits_two(site, monkeypatch, capsys):
    code, out = run_main(monkeypatch, capsys, "--sitemap", site.url("/nope.xml"))
    assert code == 2 and "404" in out.err


def test_main_unreachable_urls_exit_two(tmp_path, monkeypatch, capsys):
    urls = tmp_path / "u.txt"
    urls.write_text("# list\nhttp://127.0.0.1:9/x\n")
    code, out = run_main(monkeypatch, capsys, "--urls", str(urls), "--skip-conditional")
    assert code == 2 and json.loads(out.out)["unverified_count"] == 1


@pytest.mark.parametrize("argv", [
    [],
    ["--urls", "u.txt", "--sitemap", "s.xml"],
    ["--urls", "u.txt", "--limit", "0"],
    ["--urls", "u.txt", "--max-redirect-hops", "-1"],
])
def test_main_usage_errors(monkeypatch, capsys, argv):
    with pytest.raises(SystemExit) as exc:
        run_main(monkeypatch, capsys, *argv)
    assert exc.value.code == 2
