"""Tests for check_robots_facets.py."""

from __future__ import annotations

import pytest

import check_robots_facets as crf

# The robots.txt a faceted site typically ships: wildcard rules for the
# Tier 4 parameters. Python's urllib.robotparser before 3.14 ignores the
# wildcards and reports every blocked URL as crawlable.
FACET_ROBOTS = """User-agent: *
Disallow: /*?*sessionid=
Disallow: /*?*sid=
Disallow: /*?*utm_
Disallow: /*?*gclid=
Disallow: /*?*fbclid=
Disallow: /*?*price_min=
Disallow: /search
"""


def write(tmp_path, text):
    path = tmp_path / "robots.txt"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_wildcard_facet_rules_pass(tmp_path, capsys):
    assert crf.main([write(tmp_path, FACET_ROBOTS)]) == 0
    assert "all assertions passed" in capsys.readouterr().out


def test_bom_does_not_hide_a_catch_all(tmp_path, capsys):
    assert crf.main([write(tmp_path, "﻿User-agent: *\nDisallow: /\n")]) == 1
    assert "https://www.example.com/category/shoes is blocked" in capsys.readouterr().out


def test_group_for_another_google_token_does_not_apply(tmp_path, capsys):
    text = FACET_ROBOTS + "\nUser-agent: Google\nDisallow: /\n"
    assert crf.main([write(tmp_path, text)]) == 0


def test_longer_allow_overrides_shorter_facet_rules():
    # Google picks the longest matching rule: Allow: /category/shoes
    # (15 characters) beats Disallow: /*?*sessionid= (14), so every
    # parameter URL under /category/shoes becomes crawlable.
    text = FACET_ROBOTS + "Disallow: /category/\nAllow: /category/shoes\n"
    found = crf.failures(crf.RobotsTxt(text))
    assert len(found) == len(crf.BLOCKED_URLS) - 1
    assert all("/category/shoes?" in f and "should be blocked" in f for f in found)


def test_missing_rules_are_reported(tmp_path, capsys):
    assert crf.main([write(tmp_path, "User-agent: *\nDisallow: /search\n")]) == 1
    out = capsys.readouterr().out
    assert out.count("is crawlable but should be blocked") == len(crf.BLOCKED_URLS) - 1


def test_fetches_over_http(site, capsys):
    url = site.add("/robots.txt", FACET_ROBOTS, content_type="text/plain")
    assert crf.main([url]) == 0


def test_404_means_everything_is_crawlable(site, capsys):
    assert crf.main([site.base + "/robots.txt"]) == 1
    assert "should be blocked" in capsys.readouterr().out


@pytest.mark.parametrize("source", ["http://127.0.0.1:9/robots.txt", "/nonexistent/robots.txt"])
def test_unreadable_robots_exits_2(source, capsys):
    assert crf.main([source]) == 2
    assert "error:" in capsys.readouterr().err


def test_server_error_exits_2(site, capsys):
    url = site.add("/robots.txt", "", status=503)
    assert crf.main([url]) == 2


@pytest.mark.parametrize("argv", [[], ["a", "b"]])
def test_usage(argv, capsys):
    assert crf.main(argv) == 2
    assert "usage:" in capsys.readouterr().err
