"""google_robots.py must give Google's answers. GOOGLE_CASES were
checked against Google's own parser (github.com/google/robotstxt); when
its `robots` binary is on PATH (or ROBOTS_BIN points at it), the cases
are run through it too."""

from __future__ import annotations

import os
import shutil
import subprocess

import pytest

from google_robots import RobotsTxt, RobotsUnavailable, load_robots, path_params_query

GOOGLE_CASES = [
    # (id, robots.txt, user agent, URL, allowed)
    ("new-group-without-blank-line",
     "User-agent: Googlebot\nDisallow: /private\nUser-agent: Bingbot\nDisallow: /\n",
     "Googlebot", "https://e.com/page", True),
    ("blank-line-inside-group",
     "User-agent: Googlebot\n\nUser-agent: Bingbot\nDisallow: /x\n",
     "Googlebot", "https://e.com/x", False),
    ("no-substring-agent-match", "User-agent: Google\nDisallow: /\n",
     "Googlebot", "https://e.com/category/shoes", True),
    ("agent-version-ignored", "User-agent: Googlebot/2.1\nDisallow: /\n",
     "Googlebot", "https://e.com/a", False),
    ("no-fallback-to-googlebot-group", "User-agent: Googlebot\nDisallow: /img\n",
     "Googlebot-Image", "https://e.com/img/a.jpg", True),
    ("bom-skipped", "﻿User-agent: *\nDisallow: /\n",
     "Googlebot", "https://e.com/category/shoes", False),
    ("disallow-typo", "User-agent: *\nDissallow: /x\n",
     "Googlebot", "https://e.com/x", False),
    ("missing-colon", "User-agent *\nDisallow /x\n",
     "Googlebot", "https://e.com/x", False),
    ("longest-match-allow", "User-agent: *\nDisallow: /category/\nAllow: /category/shoes\n",
     "Googlebot", "https://e.com/category/shoes", True),
    ("facet-wildcard", "User-agent: *\nDisallow: /*?*sid=\n",
     "Googlebot", "https://e.com/category/shoes?color=red&sid=x", False),
    ("facet-wildcard-other-param", "User-agent: *\nDisallow: /*?*sessionid=\n",
     "Googlebot", "https://e.com/category/shoes?color=red", True),
    ("end-anchor", "User-agent: *\nDisallow: /*.json$\n",
     "Googlebot", "https://e.com/data.json", False),
    ("end-anchor-with-query", "User-agent: *\nDisallow: /category/shoes$\n",
     "Googlebot", "https://e.com/category/shoes?color=black", True),
    ("wildcards-count-toward-length", "User-agent: *\nAllow: /docs\nDisallow: /*.pdf$\n",
     "Googlebot", "https://e.com/docs/a.pdf", False),
    ("non-ascii-pattern-escaped", "User-agent: *\nDisallow: /café\n",
     "Googlebot", "https://e.com/caf%C3%A9", False),
    ("dollar-mid-pattern-is-literal", "User-agent: *\nDisallow: /a$b\n",
     "Googlebot", "https://e.com/a$b", False),
    ("index-html-allow-covers-directory",
     "User-agent: *\nDisallow: /\nAllow: /index.html\n",
     "Googlebot", "https://e.com/", True),
    ("specific-group-ignores-star",
     "User-agent: *\nDisallow: /a\n\nUser-agent: Googlebot\nAllow: /b\n",
     "Googlebot", "https://e.com/a", True),
    ("rule-before-any-agent-ignored", "Disallow: /\nUser-agent: *\nAllow: /x\n",
     "Googlebot", "https://e.com/a", True),
    ("no-matching-group", "User-agent: Bingbot\nDisallow: /\n",
     "Googlebot", "https://e.com/a", True),
]

CASE_PARAMS = [pytest.param(*case[1:], id=case[0]) for case in GOOGLE_CASES]


@pytest.mark.parametrize(("robots", "user_agent", "url", "allowed"), CASE_PARAMS)
def test_matches_google(robots, user_agent, url, allowed):
    assert RobotsTxt(robots).can_fetch(user_agent, url) is allowed


def _google_binary():
    return shutil.which(os.environ.get("ROBOTS_BIN", "robots"))


@pytest.mark.skipif(_google_binary() is None, reason="Google's robots binary is not on PATH")
@pytest.mark.parametrize(("robots", "user_agent", "url", "allowed"), CASE_PARAMS)
def test_google_binary_agrees(tmp_path, robots, user_agent, url, allowed):
    path = tmp_path / "robots.txt"
    path.write_bytes(robots.encode("utf-8"))
    result = subprocess.run([_google_binary(), str(path), user_agent, url], capture_output=True, check=False)
    assert result.returncode == (0 if allowed else 1), result.stdout


@pytest.mark.parametrize(("url", "path"), [
    ("https://e.com", "/"),
    ("https://e.com/a/b?x=1#frag", "/a/b?x=1"),
    ("https://e.com?x=1", "/?x=1"),
    ("/relative/path", "/relative/path"),
])
def test_path_params_query(url, path):
    assert path_params_query(url) == path


def test_load_from_file(tmp_path):
    path = tmp_path / "robots.txt"
    path.write_bytes(b"User-agent: *\nDisallow: /search\n")
    assert not load_robots(str(path)).can_fetch("Googlebot", "https://e.com/search?q=x")


def test_missing_file_is_unavailable(tmp_path):
    with pytest.raises(RobotsUnavailable, match="cannot read"):
        load_robots(str(tmp_path / "nope.txt"))


def test_load_from_url(site):
    url = site.add("/robots.txt", "User-agent: *\nDisallow: /search\n", content_type="text/plain")
    assert not load_robots(url).can_fetch("Googlebot", "https://e.com/search")


@pytest.mark.parametrize("status", [403, 404, 410])
def test_4xx_means_no_rules(site, status):
    url = site.add("/robots.txt", "User-agent: *\nDisallow: /\n", status=status)
    assert load_robots(url).can_fetch("Googlebot", "https://e.com/anything")


@pytest.mark.parametrize("status", [429, 500, 503])
def test_5xx_and_429_are_unavailable(site, status):
    url = site.add("/robots.txt", "", status=status)
    with pytest.raises(RobotsUnavailable, match=str(status)):
        load_robots(url)


def test_unreachable_host_is_unavailable(site):
    with pytest.raises(RobotsUnavailable, match="cannot fetch"):
        load_robots("http://127.0.0.1:9/robots.txt")
