"""Tests for robots-post-deploy-smoke.py against a local HTTP server."""

from __future__ import annotations

import hashlib

import pytest
from conftest import CHAPTER, load_script, run_main

smoke = load_script("robots-post-deploy-smoke.py", "robots_post_deploy_smoke")

GOOD = "User-agent: *\nDisallow: /admin/\nDisallow: /cart\nDisallow: /account/\nDisallow: /search\n"


@pytest.fixture
def run(monkeypatch, capsys):
    def go(*argv):
        code, report, err = run_main(smoke, monkeypatch, capsys, *argv)
        checks = sorted((f["severity"], f["check"]) for f in report["findings"]) if report else None
        return code, checks, err
    return go


def test_healthy_file(site, run):
    url = site.add("/robots.txt", GOOD)
    digest = hashlib.sha256(GOOD.encode()).hexdigest()
    code, checks, _ = run("--robots-url", url, "--expected-hash", digest.upper(),
                          "--tests", str(CHAPTER / "tests" / "robots-tests.yaml"))
    assert (code, checks) == (0, [])


def test_staging_file_with_a_bom_is_caught(site, run):
    url = site.add("/robots.txt", "﻿User-agent: *\nDisallow: /\n".encode())
    assert run("--robots-url", url)[:2] == (1, [("error", "googlebot_blocked")])


def test_non_ascii_rules_are_read_as_utf8(site, run, tmp_path):
    """No charset in the Content-Type: the body is still UTF-8."""
    url = site.add("/robots.txt", "User-agent: *\nDisallow: /café\n".encode())
    tests = tmp_path / "suite.json"
    tests.write_text('{"blocked": [{"user_agent": "Googlebot", "url": "https://e.com/caf%C3%A9"}]}')
    assert run("--robots-url", url, "--tests", str(tests))[:2] == (0, [])


@pytest.mark.parametrize("status, check", [(404, "status"), (503, "status"), (301, "canonical_redirect")])
def test_canonical_url_must_serve_200(site, run, status, check):
    if status == 301:
        url = site.redirect("/robots.txt", "/other.txt")
    else:
        url = site.add("/robots.txt", "x", status=status)
    assert run("--robots-url", url)[:2] == (1, [("error", check)])


def test_empty_file_and_wrong_content_type_warn(site, run):
    url = site.add("/robots.txt", b"", content_type="text/html")
    assert run("--robots-url", url)[:2] == (0, [("warning", "content_type"), ("warning", "empty_body")])


def test_hash_mismatch(site, run):
    url = site.add("/robots.txt", GOOD)
    assert run("--robots-url", url, "--expected-hash", "0" * 64)[:2] == (1, [("error", "hash_mismatch")])


# Alternative hosts ---------------------------------------------------------------

def test_alternative_host_redirect_chain_to_canonical(site, run):
    canonical = site.add("/robots.txt", GOOD)
    site.redirect("/robots.txt", site.url("/robots.txt", host="localhost") + "?hop", host="localhost")
    site.redirect("/robots.txt?hop", canonical, host="localhost")
    code, checks, _ = run("--robots-url", canonical, "--also-check", site.url("/robots.txt", host="localhost"))
    assert (code, checks) == (0, [])


def test_alternative_host_redirecting_elsewhere(site, run):
    canonical = site.add("/robots.txt", GOOD)
    site.add("/robots.txt", GOOD, host="localhost")
    site.redirect("/alt/robots.txt", site.url("/robots.txt", host="localhost"))
    code, checks, _ = run("--robots-url", canonical, "--also-check", site.url("/alt/robots.txt"))
    assert (code, checks) == (0, [("warning", "alt_host_redirect")])


def test_alternative_host_redirecting_to_an_unreachable_host(site, run):
    canonical = site.add("/robots.txt", GOOD)
    site.redirect("/alt/robots.txt", "http://unreachable.invalid/robots.txt")
    _, checks, _ = run("--robots-url", canonical, "--also-check", site.url("/alt/robots.txt"))
    assert checks == [("warning", "alt_host_redirect")]


def test_alternative_host_serving_a_staging_file(site, run):
    canonical = site.add("/robots.txt", GOOD)
    alt = site.add("/robots.txt", "User-agent: *\nDisallow: /\n", host="localhost")
    assert run("--robots-url", canonical, "--also-check", alt)[:2] == (1, [("error", "alt_host_blocks_googlebot")])


def test_alternative_host_redirect_loop(site, run):
    canonical = site.add("/robots.txt", GOOD)
    site.redirect("/a/robots.txt", "/b/robots.txt")
    site.redirect("/b/robots.txt", "/a/robots.txt")
    _, checks, _ = run("--robots-url", canonical, "--also-check", site.url("/a/robots.txt"))
    assert checks == [("warning", "alt_host_redirect")]


def test_alternative_host_error_status(site, run):
    canonical = site.add("/robots.txt", GOOD)
    assert run("--robots-url", canonical, "--also-check", site.url("/missing/robots.txt"))[:2] == (
        1, [("error", "alt_host_status")])


# Command line ------------------------------------------------------------------------

@pytest.mark.parametrize("argv", [
    [],
    ["--robots-url", "example.com/robots.txt"],
    ["--robots-url", "https://e.com/robots.txt", "--also-check", "e.com"],
])
def test_usage_errors_exit_two(run, argv):
    assert run(*argv)[0] == 2


def test_bad_suite_exits_two_before_fetching(tmp_path, run):
    suite = tmp_path / "suite.yaml"
    suite.write_text("allowed: nope\n")
    code, checks, err = run("--robots-url", "http://127.0.0.1:9/robots.txt", "--tests", str(suite))
    assert code == 2 and checks is None and "allowed" in err
