"""Tests for hreflang-validator.py. Remote sitemaps and live URL checks
use a local HTTP server, so nothing touches the network."""

from __future__ import annotations

import gzip
import json
import sys

import pytest
from conftest import CHAPTER, load_script

hv = load_script("hreflang-validator.py", "hreflang_validator")

SM = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'
XHTML = 'xmlns:xhtml="http://www.w3.org/1999/xhtml"'


def urlset(pages: dict[str, dict[str, str]], ns: str = SM) -> str:
    """Build a sitemap from {page: {code: href}}."""
    body = ""
    for page, alternates in pages.items():
        links = "".join(
            f'<xhtml:link rel="alternate" hreflang="{code}" href="{href}"/>'
            for code, href in alternates.items()
        )
        body += f"<url><loc>{page}</loc>{links}</url>"
    return f"<urlset {ns} {XHTML}>{body}</urlset>"


def cluster(*pages: str, x_default: str | None = None, codes=None) -> dict[str, dict[str, str]]:
    """A complete cluster: every page declares every page."""
    codes = codes or [p.rstrip("/").rsplit("/", 1)[-1] for p in pages]
    alternates = dict(zip(codes, pages, strict=True))
    if x_default:
        alternates["x-default"] = x_default
    return {p: dict(alternates) for p in pages}


def write(tmp_path, text: str, name: str = "sitemap.xml"):
    path = tmp_path / name
    path.write_text(text, encoding="utf-8")
    return str(path)


EN, DE = "https://e.com/en", "https://e.com/de"


# Loading sitemaps -----------------------------------------------------------

def test_example_sitemap_is_clean():
    hreflang_map = hv.parse_sitemap(str(CHAPTER / "hreflang-sitemap.example.xml"))
    assert len(hreflang_map) == 4
    assert hv.validate_bidirectional(hreflang_map) == []
    assert hv.validate_self_reference(hreflang_map) == []
    assert hv.validate_language_codes(hreflang_map) == []
    assert hv.validate_x_default(hreflang_map, require=True) == []


def test_sitemap_without_namespace(tmp_path):
    text = urlset(cluster(EN, DE), ns="")
    assert set(hv.parse_sitemap(write(tmp_path, text))) == {EN, DE}


def test_gzipped_remote_sitemap(site):
    body = gzip.compress(urlset(cluster(EN, DE)).encode())
    url = site.add("/s.xml.gz", body, headers=[("Content-Type", "application/gzip")])
    assert set(hv.parse_sitemap(url)) == {EN, DE}


def test_sitemap_index_reports_broken_children(site):
    child = site.add("/a.xml", urlset(cluster(EN, DE)))
    index = site.add(
        "/index.xml",
        f"<sitemapindex {SM}><sitemap><loc>{child}</loc></sitemap>"
        f"<sitemap><loc>{site.url('/missing.xml')}</loc></sitemap></sitemapindex>",
    )
    issues: list[dict] = []
    assert set(hv.parse_sitemap(index, issues=issues)) == {EN, DE}
    assert [(i["severity"], i["rule"]) for i in issues] == [("unverified", "sitemap_unreadable")]
    assert "missing.xml" in issues[0]["message"]


def test_sitemap_index_that_lists_itself_terminates(site):
    index = site.url("/index.xml")
    site.add("/index.xml", f"<sitemapindex {SM}><sitemap><loc>{index}</loc></sitemap></sitemapindex>")
    assert hv.parse_sitemap(index) == {}


@pytest.mark.parametrize("path, body", [
    ("/missing.xml", None),
    ("/html.xml", "<html><body>Not a sitemap</body></html>"),
    ("/broken.xml", "<urlset"),
])
def test_unreadable_top_level_sitemap_raises(site, path, body):
    if body is not None:
        site.add(path, body)
    with pytest.raises(hv.InputError):
        hv.parse_sitemap(site.url(path))


def test_missing_local_file_raises(tmp_path):
    with pytest.raises(hv.InputError):
        hv.parse_sitemap(str(tmp_path / "nope.xml"))


def test_entities_are_not_expanded(tmp_path):
    text = (
        '<?xml version="1.0"?><!DOCTYPE u [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
        f'<urlset {SM} {XHTML}><url><loc>{EN}/&x;</loc>'
        f'<xhtml:link rel="alternate" hreflang="en" href="{EN}"/></url></urlset>'
    )
    hreflang_map = hv.parse_sitemap(write(tmp_path, text))
    assert not any("root:" in page for page in hreflang_map)


def test_rel_tokens_and_case(tmp_path):
    text = (
        f"<urlset {SM} {XHTML}><url><loc>{EN}</loc>"
        f'<xhtml:link rel="Alternate" hreflang="EN-GB" href="{EN}"/>'
        f'<xhtml:link rel="canonical" hreflang="de" href="{DE}"/></url></urlset>'
    )
    assert hv.parse_sitemap(write(tmp_path, text)) == {EN: {"en-gb": EN}}


# Parse-time problems ----------------------------------------------------------

def test_duplicate_code_with_different_urls_is_reported(tmp_path):
    pages = cluster(EN, DE)
    text = urlset(pages).replace(
        f'<xhtml:link rel="alternate" hreflang="de" href="{DE}"/>',
        f'<xhtml:link rel="alternate" hreflang="de" href="{DE}-old"/>'
        f'<xhtml:link rel="alternate" hreflang="de" href="{DE}"/>',
        1,
    )
    issues: list[dict] = []
    hv.parse_sitemap(write(tmp_path, text), issues=issues)
    assert [i["rule"] for i in issues] == ["conflicting_hreflang"]


def test_same_code_and_url_twice_is_fine(tmp_path):
    text = urlset(cluster(EN, DE)).replace("</url>", f'<xhtml:link rel="alternate" hreflang="en" href="{EN}"/></url>', 1)
    issues: list[dict] = []
    hv.parse_sitemap(write(tmp_path, text), issues=issues)
    assert issues == []


def test_relative_href_is_an_error(tmp_path):
    text = urlset({EN: {"en": EN, "de": "/de"}})
    issues: list[dict] = []
    assert hv.parse_sitemap(write(tmp_path, text), issues=issues) == {EN: {"en": EN}}
    assert [i["rule"] for i in issues] == ["href_not_absolute"]


# Graph rules -------------------------------------------------------------------

def test_missing_return_link_and_missing_target():
    hreflang_map = {
        EN: {"en": EN, "de": DE, "fr": "https://e.com/fr"},
        DE: {"de": DE},
    }
    rules = sorted(i["rule"] for i in hv.validate_bidirectional(hreflang_map))
    assert rules == ["missing_return_link", "missing_target_entry"]


def test_missing_self_reference():
    issues = hv.validate_self_reference({EN: {"de": DE}, DE: {"de": DE, "en": EN}})
    assert [i["message"].split()[0] for i in issues] == [EN]


def test_x_default_per_cluster():
    two_clusters = {**cluster(EN, DE), **cluster("https://e.com/a/en", "https://e.com/a/de", codes=["en", "de"], x_default="https://e.com/a/")}
    issues = hv.validate_x_default(two_clusters)
    assert [i["severity"] for i in issues] == ["warning"]
    assert hv.validate_x_default(cluster(EN, DE), require=True)[0]["severity"] == "error"


# Language and region codes ---------------------------------------------------------

@pytest.mark.parametrize("code", [
    "en", "en-gb", "en-us", "uk", "uk-ua", "zh-hant", "zh-hant-tw", "es-419", "pt-br", "x-default", "sh",
])
def test_valid_codes(code):
    assert hv.check_code(code) is None


@pytest.mark.parametrize("code, rule, hint", [
    ("en-uk", "unknown_region_code", "gb"),
    ("jp", "unknown_language_code", "ja"),
    ("cn-zh", "unknown_language_code", "zh"),
    ("xx", "unknown_language_code", None),
    ("de-zz", "unknown_region_code", None),
    ("en-eu", "unknown_region_code", "European Union"),
    ("en_gb", "invalid_code_format", None),
    ("eng", "invalid_code_format", None),
    ("x-defaults", "invalid_code_format", None),
])
def test_invalid_codes_are_errors(code, rule, hint):
    severity, got_rule, why = hv.check_code(code)
    assert (severity, got_rule) == ("error", rule)
    if hint:
        assert hint in why


def test_kanuri_is_valid_but_suspicious():
    assert hv.check_code("kr")[:2] == ("warning", "likely_wrong_language_code")


def test_validate_language_codes_reports_each_page():
    issues = hv.validate_language_codes({EN: {"en-uk": EN}, DE: {"uk": DE}})
    assert [(i["severity"], i["rule"]) for i in issues] == [("error", "unknown_region_code")]


# Live URL checks --------------------------------------------------------------------

def test_live_check_statuses(site):
    en = site.add("/en", "ok")
    de = site.redirect("/de", "/de/")
    fr = site.url("/fr")  # 404
    xd = site.redirect("/", "/en", status=302)
    hreflang_map = {en: {"en": en, "de": de, "fr": fr, "x-default": xd}}
    found = {(i["severity"], i["rule"]) for i in hv.validate_live_urls(hreflang_map)}
    assert found == {("error", "url_redirects"), ("error", "url_non_200"), ("warning", "x_default_redirects")}


def test_redirecting_x_default_that_is_also_a_language_url_is_an_error(site):
    en = site.redirect("/en", "/en/")
    issues = hv.validate_live_urls({en: {"en": en, "x-default": en}})
    assert [i["rule"] for i in issues] == ["url_redirects"]


def test_head_rejected_falls_back_to_get(site):
    url = site.add("/en", "ok")
    site.routes["/en"].head_status = 405
    assert hv.validate_live_urls({url: {"en": url}}) == []
    assert site.requests == [("HEAD", "/en"), ("GET", "/en")]


def test_unreachable_url_is_unverified():
    url = "http://127.0.0.1:9/en"
    issues = hv.validate_live_urls({url: {"en": url}})
    assert [(i["severity"], i["rule"]) for i in issues] == [("unverified", "url_fetch_failed")]


@pytest.mark.parametrize("severities, code", [
    ([], 0),
    (["warning"], 0),
    (["unverified", "warning"], 2),
    (["unverified", "error"], 1),
])
def test_exit_code(severities, code):
    assert hv.exit_code([{"severity": s} for s in severities]) == code


# main() ------------------------------------------------------------------------------

def run_main(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["hreflang-validator.py", *argv])
    code = hv.main()
    return code, capsys.readouterr()


def test_main_clean_sitemap(tmp_path, monkeypatch, capsys):
    path = write(tmp_path, urlset(cluster(EN, DE, x_default=EN)))
    code, out = run_main(monkeypatch, capsys, "--sitemap", path)
    report = json.loads(out.out)
    assert code == 0 and report["urls_with_hreflang"] == 2 and report["issues"] == []


def test_main_errors_exit_one(tmp_path, monkeypatch, capsys):
    path = write(tmp_path, urlset({EN: {"en-uk": EN}}))
    out_file = tmp_path / "report.json"
    code, out = run_main(monkeypatch, capsys, "--sitemap", path, "--output", str(out_file))
    assert code == 1 and out.out == ""
    assert json.loads(out_file.read_text())["error_count"] == 1


def test_main_unreadable_sitemap_exits_two(site, monkeypatch, capsys):
    code, out = run_main(monkeypatch, capsys, "--sitemap", site.url("/missing.xml"))
    assert code == 2 and "FATAL" in out.err and "404" in out.err


def test_main_broken_child_sitemap_exits_two(site, monkeypatch, capsys):
    child = site.add("/a.xml", urlset(cluster(EN, DE, x_default=EN)))
    index = site.add(
        "/index.xml",
        f"<sitemapindex {SM}><sitemap><loc>{child}</loc></sitemap>"
        f"<sitemap><loc>{site.url('/gone.xml')}</loc></sitemap></sitemapindex>",
    )
    code, out = run_main(monkeypatch, capsys, "--sitemap", index)
    assert code == 2 and json.loads(out.out)["unverified_count"] == 1
