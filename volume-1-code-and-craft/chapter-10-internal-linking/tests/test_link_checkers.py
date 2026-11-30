"""Tests for internal-link-validator.sh and check-links.sh, run against a
local HTTP server. Needs bash, curl, and perl."""

from __future__ import annotations

import shutil
import subprocess

import pytest
from conftest import CHAPTER

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("bash", "curl", "perl")),
    reason="needs bash, curl, and perl",
)

VALIDATOR = CHAPTER / "internal-link-validator.sh"
CHECK_LINKS = CHAPTER / "check-links.sh"


def run(script, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", str(script), *args], capture_output=True, text=True, timeout=60, check=False
    )


def validate(site, tmp_path, *pages: str, base: str | None = None):
    urls = tmp_path / "urls.txt"
    urls.write_text("# pages\n\n" + "".join(f"{site.url(p)}\r\n" for p in pages))
    return run(VALIDATOR, "--base-url", base or site.base, "--urls-file", str(urls))


def ok_pages(site, *paths: str) -> None:
    for path in paths:
        site.add(path, "ok")


def test_relative_and_quoted_links_are_resolved_and_checked(site, tmp_path):
    site.add("/shop/boots/", """
        <a href="/">home</a>
        <a href="?page=2">2</a>
        <a href="child">child</a>
        <a href="../sale">sale</a>
        <a href='/single'>single</a>
        <a href=/unquoted>unquoted</a>
        <a href="/q?a=1&amp;b=2">amp</a>
    """)
    ok_pages(site, "/", "/shop/boots/?page=2", "/shop/boots/child", "/shop/sale",
             "/single", "/unquoted", "/q?a=1&b=2")
    result = validate(site, tmp_path, "/shop/boots/")
    assert result.returncode == 0, result.stdout
    assert "All 7 internal links" in result.stdout


def test_broken_relative_link_is_reported(site, tmp_path):
    site.add("/shop/", '<a href="missing">x</a>')
    result = validate(site, tmp_path, "/shop/")
    assert result.returncode == 1
    assert f"{site.url('/shop/missing')} (HTTP 404)" in result.stdout


def test_links_outside_anchors_are_ignored(site, tmp_path):
    site.add("/p", """
        <!-- <a href="/commented-out">old</a> -->
        <script>const html = '<a href="/in-script">x</a>';</script>
        <template><a href="/in-template">x</a></template>
        <link rel="stylesheet" href="/missing.css">
        <a href="#top">top</a><a href="mailto:a@b.c">mail</a><a href="javascript:void(0)">js</a>
        <a href="/ok#section">ok</a>
    """)
    ok_pages(site, "/ok")
    result = validate(site, tmp_path, "/p")
    assert result.returncode == 0, result.stdout
    assert "All 1 internal links" in result.stdout


def test_other_hosts_are_not_requested(site, tmp_path):
    site.add("/p", '<a href="//cdn.example.invalid/x">cdn</a><a href="https://other.invalid/">o</a>')
    result = validate(site, tmp_path, "/p")
    assert result.returncode == 0
    assert "All 0 internal links" in result.stdout


def test_redirecting_link_fails(site, tmp_path):
    site.add("/p", '<a href="/old">old</a>')
    site.redirect("/old", "/new")
    ok_pages(site, "/new")
    result = validate(site, tmp_path, "/p")
    assert result.returncode == 1
    assert "HTTP 301, redirects to" in result.stdout and result.stdout.rstrip().endswith("/new)")


def test_base_href_is_used_for_resolution(site, tmp_path):
    site.add("/p", '<base href="/docs/v2/"><a href="intro">intro</a>')
    ok_pages(site, "/docs/v2/intro")
    assert validate(site, tmp_path, "/p").returncode == 0


def test_page_with_error_status_fails_and_is_not_crawled(site, tmp_path):
    site.add("/gone", '<a href="/elsewhere">x</a>', status=404)
    result = validate(site, tmp_path, "/gone")
    assert result.returncode == 1
    assert "returned HTTP 404" in result.stdout
    assert "/elsewhere" not in site.requests


def test_each_link_is_requested_once(site, tmp_path):
    for p in ("/a", "/b"):
        site.add(p, '<a href="/shared">s</a>')
    ok_pages(site, "/shared")
    assert validate(site, tmp_path, "/a", "/b").returncode == 0
    assert site.requests.count("/shared") == 1


@pytest.mark.parametrize("args", [
    [],
    ["--base-url"],
    ["--base-url", "http://e.com", "--urls-file"],
    ["--base-url", "e.com", "--urls-file", "URLS"],
    ["--base-url", "http://e.com", "--urls-file", "/no/such/file"],
    ["--base-url", "http://e.com", "--urls-file", "EMPTY"],
    ["--bogus"],
])
def test_validator_usage_errors_exit_two(tmp_path, args):
    urls = tmp_path / "urls.txt"
    urls.write_text("http://e.com/\n")
    empty = tmp_path / "empty.txt"
    empty.write_text("# nothing\n")
    args = [str(urls) if a == "URLS" else str(empty) if a == "EMPTY" else a for a in args]
    assert run(VALIDATOR, *args).returncode == 2


# check-links.sh -------------------------------------------------------------

def sitemap(*urls: str) -> str:
    locs = "".join(f"<url><loc>{u}</loc></url>" for u in urls)
    return f'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{locs}</urlset>'


def test_check_links_reads_the_sitemap(site):
    site.add("/sitemap.xml", sitemap(site.url("/p")))
    site.add("/p", '<a href="//cdn.example.invalid/lib.js">cdn</a><a href="/ok">ok</a>')
    ok_pages(site, "/ok")
    result = run(CHECK_LINKS, site.base)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "All 1 internal links" in result.stdout


def test_check_links_follows_a_sitemap_index(site):
    site.add("/child.xml", sitemap(site.url("/p")))
    site.add("/index.xml", '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
             f'<sitemap><loc>{site.url("/child.xml")}</loc></sitemap></sitemapindex>')
    site.add("/p", '<a href="/broken">b</a>')
    result = run(CHECK_LINKS, site.base, site.url("/index.xml"))
    assert result.returncode == 1
    assert "/broken (HTTP 404)" in result.stdout


def test_check_links_usage_and_empty_sitemap(site):
    assert run(CHECK_LINKS).returncode == 2
    site.add("/sitemap.xml", sitemap())
    assert run(CHECK_LINKS, site.base).returncode == 2
