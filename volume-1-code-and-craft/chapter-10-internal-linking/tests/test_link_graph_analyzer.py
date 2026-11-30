"""Tests for link-graph-analyzer.py. Sitemaps come from a local HTTP server."""

from __future__ import annotations

import gzip
import json
import sys

import pytest
from conftest import load_script

lga = load_script("link-graph-analyzer.py", "link_graph_analyzer")

HOME = "https://e.com/"


def write_csv(tmp_path, text: str, name: str = "crawl.csv", bom: bool = False):
    path = tmp_path / name
    path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode("utf-8"))
    return path


def graph(tmp_path, rows: list[tuple[str, str]], homepage: str | None = HOME):
    text = "source_url,target_url\n" + "".join(f"{s},{t}\n" for s, t in rows)
    return lga.build_graph(write_csv(tmp_path, text), homepage=homepage)


# Reading crawl exports ----------------------------------------------------

def test_screaming_frog_all_inlinks_export(tmp_path):
    text = (
        "Type,Source,Destination,Anchor\n"
        "Hyperlink,https://e.com/,https://e.com/a,Shoes\n"
        "Image,https://e.com/,https://e.com/logo.png,\n"
        "CSS,https://e.com/,https://e.com/app.css,\n"
    )
    g = lga.build_graph(write_csv(tmp_path, text, bom=True), homepage=HOME)
    assert sorted(g.nodes()) == ["https://e.com/", "https://e.com/a"]
    assert g.edges["https://e.com/", "https://e.com/a"]["anchor"] == "Shoes"
    assert g.graph["non_hyperlink_rows_ignored"] == 2


def test_byte_order_mark_with_canonical_headers(tmp_path):
    text = "source_url,target_url\nhttps://e.com/,https://e.com/a\n"
    g = lga.build_graph(write_csv(tmp_path, text, bom=True))
    assert g.number_of_edges() == 1


def test_legacy_column_names(tmp_path):
    g = lga.build_graph(write_csv(tmp_path, "source,destination\nhttps://e.com/,https://e.com/a\n"))
    assert g.number_of_edges() == 1


def test_missing_columns_name_what_was_found(tmp_path):
    with pytest.raises(lga.InputError, match="Found columns: \\['from', 'to'\\]"):
        lga.build_graph(write_csv(tmp_path, "from,to\na,b\n"))


# URL normalization ---------------------------------------------------------

@pytest.mark.parametrize("raw, expected", [
    ("https://e.com/a#reviews", "https://e.com/a"),
    ("HTTPS://E.COM:443/A?x=1#y", "https://e.com/A?x=1"),
    ("http://e.com:8080/a/", "http://e.com:8080/a/"),
    ("  https://e.com/a  ", "https://e.com/a"),
])
def test_normalize_url(raw, expected):
    assert lga.normalize_url(raw) == expected


def test_fragment_links_join_the_page_node(tmp_path):
    g = graph(tmp_path, [(HOME, "https://e.com/a#reviews"), ("https://e.com/a", HOME)])
    report = lga.analyze(g, HOME)
    assert report["total_pages_in_graph"] == 2
    assert report["unreachable_from_homepage_count"] == 0


def test_off_host_links_are_ignored_and_counted(tmp_path):
    g = graph(tmp_path, [
        (HOME, "https://e.com/a"),
        (HOME, "https://twitter.com/e"),
        ("https://E.com/a", HOME),
    ])
    report = lga.analyze(g, HOME)
    assert report["total_pages_in_graph"] == 2
    assert report["external_links_ignored"] == 1


# Orphans, depth, reachability ------------------------------------------------

def test_self_link_does_not_hide_an_orphan(tmp_path):
    g = graph(tmp_path, [(HOME, "https://e.com/a"), ("https://e.com/b", "https://e.com/b")])
    report = lga.analyze(g, HOME)
    assert report["orphans_zero_inbound"] == ["https://e.com/b"]


def test_percent_within_depth_three_counts_unreachable_pages(tmp_path):
    rows = [(HOME, "https://e.com/a"), ("https://e.com/x", "https://e.com/y"),
            ("https://e.com/y", "https://e.com/x")]
    report = lga.analyze(graph(tmp_path, rows), HOME)
    assert report["pages_at_or_below_depth_3"] == 2
    assert report["percent_at_or_below_depth_3"] == 50.0


def test_depth_distribution_is_ordered_shallow_to_deep(tmp_path):
    chain = ["https://e.com/", *[f"https://e.com/{i}" for i in range(1, 7)]]
    rows = list(zip(chain, chain[1:], strict=False)) + [(chain[1], HOME)]
    dist = lga.analyze(graph(tmp_path, rows), HOME)["depth_distribution"]
    assert list(dist) == ["0 (homepage)", "1", "2", "3", "4", "5+"]
    assert dist["5+"] == 2


def test_homepage_trailing_slash_is_matched(tmp_path):
    report = lga.analyze(graph(tmp_path, [(HOME, "https://e.com/a")]), "https://E.com")
    assert report["homepage_present_in_graph"] is True
    assert report["homepage"] == HOME


def test_sitemap_urls_are_normalized_before_the_diff(tmp_path):
    g = graph(tmp_path, [(HOME, "https://e.com/a"), ("https://e.com/a", HOME)])
    report = lga.analyze(g, HOME, sitemap_urls={"https://E.com/a#x", "https://e.com/orphan"})
    assert report["sitemap_diff"]["in_sitemap_only"] == ["https://e.com/orphan"]
    assert report["total_at_risk"] == ["https://e.com/orphan"]


@pytest.mark.parametrize("report, code", [
    ({"homepage_present_in_graph": True, "total_at_risk_count": 0}, 0),
    ({"homepage_present_in_graph": True, "total_at_risk_count": 1}, 1),
    ({"homepage_present_in_graph": False, "total_at_risk_count": 0}, 2),
])
def test_exit_code(report, code):
    assert lga.exit_code(report) == code


# Sitemaps -------------------------------------------------------------------

NS = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


def urlset(*locs: str, ns: str = NS) -> str:
    return f"<urlset {ns}>" + "".join(f"<url><loc>{u}</loc></url>" for u in locs) + "</urlset>"


def test_sitemap_without_namespace(site):
    url = site.add("/s.xml", urlset("https://e.com/a", ns=""))
    assert lga.parse_sitemap(url) == {"https://e.com/a"}


def test_gzipped_sitemap(site):
    url = site.add("/s.xml.gz", gzip.compress(urlset("https://e.com/a").encode()),
                   headers=[("Content-Type", "application/gzip")])
    assert lga.parse_sitemap(url) == {"https://e.com/a"}


def test_sitemap_index_reports_broken_children(site):
    child = site.add("/a.xml", urlset("https://e.com/a"))
    index = site.add("/index.xml", f"<sitemapindex {NS}><sitemap><loc>{child}</loc></sitemap>"
                     f"<sitemap><loc>{site.url('/missing.xml')}</loc></sitemap></sitemapindex>")
    errors: list[str] = []
    assert lga.parse_sitemap(index, errors=errors) == {"https://e.com/a"}
    assert len(errors) == 1 and "missing.xml" in errors[0]


@pytest.mark.parametrize("path, body, status", [
    ("/missing.xml", None, None),
    ("/html.xml", "<html><body>Not a sitemap</body></html>", 200),
    ("/broken.xml", "<urlset", 200),
])
def test_unreadable_top_level_sitemap_raises(site, path, body, status):
    if body is not None:
        site.add(path, body, status=status)
    with pytest.raises(lga.InputError):
        lga.parse_sitemap(site.url(path))


def test_sitemap_entities_are_not_expanded(site):
    body = ('<?xml version="1.0"?><!DOCTYPE u [<!ENTITY x SYSTEM "file:///etc/passwd">]>'
            f'<urlset {NS}><url><loc>https://e.com/&x;</loc></url></urlset>')
    url = site.add("/xxe.xml", body)
    assert not any("root:" in u for u in lga.parse_sitemap(url))


# main() -----------------------------------------------------------------------

def run_main(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["link-graph-analyzer.py", *argv])
    code = lga.main()
    return code, capsys.readouterr()


HEALTHY = "source_url,target_url\nhttps://e.com/,https://e.com/a\nhttps://e.com/a,https://e.com/\n"


def test_main_healthy_graph_exits_zero(tmp_path, monkeypatch, capsys):
    crawl = write_csv(tmp_path, HEALTHY)
    html = tmp_path / "r.html"
    code, out = run_main(monkeypatch, capsys, "--crawl", str(crawl), "--homepage", HOME,
                         "--pagerank", "--html", str(html))
    assert code == 0
    report = json.loads(out.out)
    assert report["total_at_risk_count"] == 0 and report["top_pages_by_pagerank"]
    assert "pagerank_error" not in report
    assert "__REPORT_DATA__" not in html.read_text()


def test_main_sitemap_only_page_fails(tmp_path, site, monkeypatch, capsys):
    crawl = write_csv(tmp_path, HEALTHY)
    sitemap = site.add("/s.xml", urlset(HOME, "https://e.com/a", "https://e.com/orphan"))
    code, _ = run_main(monkeypatch, capsys, "--crawl", str(crawl), "--homepage", HOME,
                       "--sitemap", sitemap)
    assert code == 1


def test_main_wrong_homepage_exits_two(tmp_path, monkeypatch, capsys):
    crawl = write_csv(tmp_path, HEALTHY)
    code, out = run_main(monkeypatch, capsys, "--crawl", str(crawl), "--homepage", "https://www.e.com/")
    assert code == 2 and "not a node" in out.err


def test_main_unreadable_sitemap_exits_two(tmp_path, site, monkeypatch, capsys):
    crawl = write_csv(tmp_path, HEALTHY)
    code, out = run_main(monkeypatch, capsys, "--crawl", str(crawl), "--homepage", HOME,
                         "--sitemap", site.url("/missing.xml"))
    assert code == 2 and "FATAL" in out.err


def test_main_bad_columns_exit_two(tmp_path, monkeypatch, capsys):
    crawl = write_csv(tmp_path, "from,to\na,b\n")
    code, out = run_main(monkeypatch, capsys, "--crawl", str(crawl), "--homepage", HOME)
    assert code == 2 and "Found columns" in out.err


def test_main_rejects_non_positive_top_n(tmp_path, monkeypatch, capsys):
    crawl = write_csv(tmp_path, HEALTHY)
    with pytest.raises(SystemExit) as exc:
        run_main(monkeypatch, capsys, "--crawl", str(crawl), "--homepage", HOME, "--top-n", "0")
    assert exc.value.code == 2


# HTML report ------------------------------------------------------------------

def test_html_report_escapes_script_breakout():
    report = {"homepage": HOME, "orphans_zero_inbound": ["https://e.com/</script><script>alert(1)"]}
    html = lga.render_html_report(report)
    assert "</script><script>alert(1)" not in html


def test_html_report_uses_the_reachable_count():
    html = lga.render_html_report({"homepage": HOME})
    assert "DATA.pages_at_or_below_depth_3" in html
