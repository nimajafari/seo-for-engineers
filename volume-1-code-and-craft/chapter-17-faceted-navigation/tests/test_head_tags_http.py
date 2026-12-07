"""Run test_facet_head_tags.py's HTTP mode against local origins: one
that follows the contract (with relative URLs and a Link-header
canonical, both valid), and broken variants it must catch."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
import requests

import test_facet_head_tags as suite

CHAPTER = Path(__file__).resolve().parent.parent
PAGE = '<html><head>{canonical}<meta name="robots" content="{robots}"></head><body></body></html>'
ROBOTS = "User-agent: *\nDisallow: /*?*sessionid=\nDisallow: /search\n"


def page(canonical_href=None, robots="index, follow"):
    link = f'<link rel="canonical" href="{canonical_href}">' if canonical_href else ""
    return PAGE.format(canonical=link, robots=robots)


def serve_good_origin(site, **overrides):
    routes = {
        "/category/shoes": dict(body=page("/category/shoes")),
        "/category/shoes?color=black": dict(body=page("?color=black")),
        "/category/shoes?color=neon-green": dict(body=page(), headers=[("X-Robots-Tag", "noindex")]),
        "/category/shoes?sort=price_asc": dict(
            body=page(), headers=[("Link", '</category/shoes>; rel="canonical"')]),
        "/category/shoes?utm_source=newsletter": dict(
            status=301, body="", headers=[("Location", "/category/shoes")]),
        "/category/shoes?color=neon-green&size=99": dict(status=404, body="none"),
        "/robots.txt": dict(body=ROBOTS, content_type="text/plain"),
    }
    routes.update(overrides)
    for path, kwargs in routes.items():
        site.add(path, **kwargs)


def run_suite(site):
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_facet_head_tags.py",
         "--base-url", site.base, "--robots-url", site.base + "/robots.txt"],
        cwd=CHAPTER, capture_output=True, text=True, check=False,
    )


def test_valid_origin_passes(site):
    serve_good_origin(site)
    result = run_suite(site)
    assert result.returncode == 0, result.stdout
    assert "skipped" not in result.stdout


@pytest.mark.parametrize(("overrides", "failing_test"), [
    ({"/category/shoes": dict(body=page("/category/shoes"), headers=[("X-Robots-Tag", "googlebot: noindex")])},
     "test_base_category_serves_index_and_self_canonical"),
    ({"/category/shoes?color=neon-green": dict(body=page("/category/shoes", robots="noindex"))},
     "test_noindex_facet_has_no_cross_canonical"),
    ({"/category/shoes?color=neon-green": dict(body=page(), headers=[("X-Robots-Tag", "otherbot: noindex")])},
     "test_uncurated_facet_serves_noindex"),
    ({"/category/shoes?sort=price_asc": dict(body=page("?sort=price_asc"))},
     "test_transparent_parameter_canonicalizes_to_base"),
    ({"/category/shoes?color=black": dict(body=page("/category/shoes"))},
     "test_curated_facet_serves_index_and_self_canonical"),
    ({"/robots.txt": dict(body="User-agent: *\nDisallow: /search\n", content_type="text/plain")},
     "test_session_pattern_is_blocked"),
])
def test_broken_origin_fails(site, overrides, failing_test):
    serve_good_origin(site, **overrides)
    result = run_suite(site)
    failed = [line for line in result.stdout.splitlines() if line.startswith(("FAILED", "ERROR"))]
    assert len(failed) == 1 and failing_test in failed[0], result.stdout


def response(html="", headers=None, url="https://www.example.com/category/shoes"):
    resp = requests.Response()
    resp.status_code = 200
    resp._content = html.encode()
    resp.encoding = "utf-8"
    resp.url = url
    resp.headers.update(headers or {})
    return resp


@pytest.mark.parametrize(("html", "header", "expected"), [
    (page(robots="index, follow"), None, {"index", "follow"}),
    (page(robots="index"), "noindex", {"index", "noindex"}),
    ('<meta name="GoogleBot" content="noindex">', None, {"noindex"}),
    ("", "googlebot: noindex, otherbot: nofollow", {"noindex"}),
    ("", "otherbot: noindex", set()),
    ("", "max-snippet: 20, noarchive", {"max-snippet: 20", "noarchive"}),
])
def test_robots_directives(html, header, expected):
    headers = {"X-Robots-Tag": header} if header else {}
    assert suite._robots_directives(response(html, headers)) == expected


def test_canonical_is_resolved_against_the_response_url():
    resp = response(page("?color=black"), url="https://www.example.com/category/shoes?color=black&x=1")
    assert suite._canonical(resp) == "https://www.example.com/category/shoes?color=black"
    assert suite._canonical(response(headers={"Link": '</c>; rel="canonical"'})) == "https://www.example.com/c"
    assert suite._canonical(response(page())) is None
