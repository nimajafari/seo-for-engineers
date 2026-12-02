"""Tests for url-design-linter.py. Remote sitemaps come from a local
HTTP server, so nothing touches the network."""

from __future__ import annotations

import gzip
import json
import sys

import pytest
from conftest import load_script

lint = load_script("url-design-linter.py", "url_design_linter")

SM = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


def urlset(*locs: str, ns: str = SM) -> str:
    return f"<urlset {ns}>" + "".join(f"<url><loc>{u}</loc></url>" for u in locs) + "</urlset>"


def rules(url: str, **overrides) -> list[str]:
    options = {
        "trailing_slash": "forbid",
        "max_length": lint.DEFAULT_MAX_LENGTH,
        "max_depth": lint.DEFAULT_MAX_DEPTH,
        "encoded_density_threshold": lint.DEFAULT_ENCODED_DENSITY_THRESHOLD,
        "insignificant": lint.DEFAULT_INSIGNIFICANT_PARAMS,
        "reserved": lint.DEFAULT_RESERVED_SLUGS,
        **overrides,
    }
    return [i["rule"] for i in lint.lint_url(url, **options)]


# Rules -------------------------------------------------------------------------

def test_clean_url():
    assert rules("https://e.com/blog/url-design") == []


def test_mixed_case_path():
    assert rules("https://e.com/Blog/URL-Design") == ["mixed_case_path"]


def test_uppercase_percent_escapes_are_not_mixed_case():
    assert "mixed_case_path" not in rules("https://e.com/caf%C3%A9")
    assert "mixed_case_path" in rules("https://e.com/Caf%C3%A9")


def test_uppercase_host_and_query_are_allowed():
    assert rules("https://E.com/blog?q=URL") == []


@pytest.mark.parametrize("url, convention, expected", [
    ("https://e.com/blog/", "forbid", ["unwanted_trailing_slash"]),
    ("https://e.com/blog", "require", ["missing_trailing_slash"]),
    ("https://e.com/blog/", "require", []),
    ("https://e.com/blog/", "skip", []),
    ("https://e.com/", "forbid", []),
    ("https://e.com", "require", []),
])
def test_trailing_slash(url, convention, expected):
    assert rules(url, trailing_slash=convention) == expected


@pytest.mark.parametrize("path", ["/feed.xml", "/img/logo.png", "/docs/guide.pdf"])
def test_files_are_exempt_from_required_trailing_slash(path):
    assert "missing_trailing_slash" not in rules(f"https://e.com{path}", trailing_slash="require")


def test_insignificant_params_case_insensitive():
    found = lint.lint_url(
        "https://e.com/p?UTM_Source=x&_ga=1&page=2",
        "forbid", 2048, 8, 0.2, lint.DEFAULT_INSIGNIFICANT_PARAMS, lint.DEFAULT_RESERVED_SLUGS,
    )
    assert [i["rule"] for i in found] == ["insignificant_params_in_canonical"]
    assert "UTM_Source, _ga" in found[0]["message"]


def test_reserved_slug_length_density_depth():
    assert rules("https://e.com/blog/admin") == ["reserved_slug_in_path"]
    assert rules("https://e.com/" + "a" * 30, max_length=20) == ["url_too_long"]
    assert rules("https://e.com/%E6%9D%B1%E4%BA%AC") == ["high_encoded_density"]
    assert rules("https://e.com/a/b/c", max_depth=2) == ["deep_path_nesting"]


def test_every_issue_carries_its_url():
    url = "https://e.com/Admin/"
    assert {i["url"] for i in lint.lint_url(url, "forbid", 2048, 8, 0.2, frozenset(), lint.DEFAULT_RESERVED_SLUGS)} == {url}


# Loading URLs ------------------------------------------------------------------

def test_sitemap_without_namespace(tmp_path):
    path = tmp_path / "s.xml"
    path.write_text(urlset("https://e.com/a", ns=""))
    assert lint.parse_sitemap_urls(str(path)) == ["https://e.com/a"]


def test_gzipped_remote_sitemap(site):
    url = site.add("/s.xml.gz", gzip.compress(urlset("https://e.com/a").encode()),
                   headers=[("Content-Type", "application/gzip")])
    assert lint.parse_sitemap_urls(url) == ["https://e.com/a"]


def test_sitemap_index_collects_children_and_reports_broken_ones(site):
    child = site.add("/a.xml", urlset("https://e.com/a", "https://e.com/b"))
    index = site.add(
        "/index.xml",
        f"<sitemapindex {SM}><sitemap><loc>{child}</loc></sitemap>"
        f"<sitemap><loc>{site.url('/gone.xml')}</loc></sitemap>"
        f"<sitemap><loc>{site.url('/index.xml')}</loc></sitemap></sitemapindex>",
    )
    errors: list[str] = []
    assert lint.parse_sitemap_urls(index, errors=errors) == ["https://e.com/a", "https://e.com/b"]
    assert len(errors) == 1 and "gone.xml" in errors[0]


@pytest.mark.parametrize("path, body", [
    ("/missing.xml", None),
    ("/page.xml", "<html><body>hi</body></html>"),
    ("/broken.xml", "<urlset"),
])
def test_unreadable_sitemap_raises(site, path, body):
    if body is not None:
        site.add(path, body)
    with pytest.raises(lint.InputError):
        lint.parse_sitemap_urls(site.url(path))


def test_sitemap_entities_are_not_expanded(tmp_path):
    path = tmp_path / "x.xml"
    path.write_text('<?xml version="1.0"?><!DOCTYPE u [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
                    + urlset("https://e.com/&x;"))
    assert not any("root:" in u for u in lint.parse_sitemap_urls(str(path)))


def test_url_file_skips_comments_and_bom(tmp_path):
    path = tmp_path / "urls.txt"
    path.write_bytes(b"\xef\xbb\xbf# list\nhttps://e.com/a\r\n\n  https://e.com/b  \n")
    assert lint.read_url_file(str(path)) == ["https://e.com/a", "https://e.com/b"]


# main() -------------------------------------------------------------------------

def run_main(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["url-design-linter.py", *argv])
    code = lint.main()
    return code, capsys.readouterr()


def write_urls(tmp_path, *urls: str) -> str:
    path = tmp_path / "urls.txt"
    path.write_text("\n".join(urls) + "\n")
    return str(path)


def test_main_clean_urls_exit_zero(tmp_path, monkeypatch, capsys):
    code, out = run_main(monkeypatch, capsys, "--urls", write_urls(tmp_path, "https://e.com/a"))
    assert code == 0 and json.loads(out.out)["urls_checked"] == 1


def test_main_errors_exit_one(tmp_path, monkeypatch, capsys):
    report = tmp_path / "r.json"
    code, out = run_main(monkeypatch, capsys, "--urls", write_urls(tmp_path, "https://e.com/A"),
                         "--output", str(report))
    assert code == 1 and out.out == ""
    assert json.loads(report.read_text())["issues_by_rule"] == {"mixed_case_path": 1}


def test_main_missing_sitemap_exits_two(site, monkeypatch, capsys):
    code, out = run_main(monkeypatch, capsys, "--sitemap", site.url("/missing.xml"))
    assert code == 2 and "FATAL" in out.err and "404" in out.err


def test_main_empty_sitemap_exits_two(site, monkeypatch, capsys):
    code, out = run_main(monkeypatch, capsys, "--sitemap", site.add("/s.xml", urlset()))
    assert code == 2 and "no URLs" in out.err


def test_main_broken_child_sitemap_exits_two(site, monkeypatch, capsys):
    child = site.add("/a.xml", urlset("https://e.com/a"))
    index = site.add("/i.xml", f"<sitemapindex {SM}><sitemap><loc>{child}</loc></sitemap>"
                     f"<sitemap><loc>{site.url('/gone.xml')}</loc></sitemap></sitemapindex>")
    code, out = run_main(monkeypatch, capsys, "--sitemap", index)
    assert code == 2 and len(json.loads(out.out)["unreadable_sitemaps"]) == 1


def test_main_missing_url_file_exits_two(tmp_path, monkeypatch, capsys):
    code, out = run_main(monkeypatch, capsys, "--urls", str(tmp_path / "nope.txt"))
    assert code == 2 and "FATAL" in out.err


@pytest.mark.parametrize("argv", [
    [],
    ["--urls", "u.txt", "--sitemap", "s.xml"],
    ["--urls", "u.txt", "--max-length", "0"],
    ["--urls", "u.txt", "--max-depth", "-1"],
    ["--urls", "u.txt", "--encoded-density", "1.5"],
    ["--urls", "u.txt", "--trailing-slash", "always"],
])
def test_main_usage_errors_exit_two(monkeypatch, capsys, argv):
    with pytest.raises(SystemExit) as exc:
        run_main(monkeypatch, capsys, *argv)
    assert exc.value.code == 2
