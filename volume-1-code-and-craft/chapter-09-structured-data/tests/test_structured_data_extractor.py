"""Tests for structured-data-extractor.py. Pages come from a local HTTP server."""

from __future__ import annotations

import json
import sys

import pytest
from conftest import CHAPTER, load_script

sde = load_script("structured-data-extractor.py", "structured_data_extractor")

PRODUCT = {
    "@context": "https://schema.org",
    "@type": "Product",
    "name": "Trail Boot",
    "image": "https://example.com/boot.png",
    "sku": "TB-1",
    "offers": {
        "@type": "Offer",
        "price": 149.99,
        "priceCurrency": "USD",
        "availability": "https://schema.org/InStock",
    },
}


def product(**changes) -> dict:
    obj = json.loads(json.dumps(PRODUCT))
    for key, value in changes.items():
        if value is None:
            obj.pop(key, None)
        else:
            obj[key] = value
    return obj


def rules(obj, raw: str | None = None) -> list[str]:
    """Rules reported for one parsed block, as audit() would run them."""
    report = sde.BlockReport(index=0, schema_type=None)
    for node in sde.flatten_blocks(obj):
        if isinstance(node, dict):
            sde.validate_block(node, report)
    sde.check_sanitization(obj, json.dumps(obj) if raw is None else raw, report)
    return [f.rule for f in report.findings]


def html(*blocks: str, script_type: str = "application/ld+json") -> str:
    scripts = "".join(f'<script type="{script_type}">{b}</script>' for b in blocks)
    return f"<!doctype html><html><head>{scripts}</head><body><h1>x</h1></body></html>"


def test_clean_product_has_no_findings():
    assert rules(PRODUCT) == []


@pytest.mark.parametrize("name", [
    "product", "article", "local-business", "breadcrumb-list",
])
def test_reference_examples_are_clean(name):
    obj = json.loads((CHAPTER / "examples" / f"{name}.example.json").read_text())
    assert rules(obj) == []


# Offers ---------------------------------------------------------------------

def test_aggregate_offer_needs_low_price_not_price():
    offers = {"@type": "AggregateOffer", "lowPrice": 99, "highPrice": 149,
              "priceCurrency": "USD", "offerCount": 3}
    assert rules(product(offers=offers)) == []
    del offers["lowPrice"]
    assert rules(product(offers=offers)) == ["aggregate_offer_missing_lowPrice"]


def test_price_may_come_from_price_specification():
    offers = {"@type": "Offer", "availability": "https://schema.org/InStock",
              "priceSpecification": {"@type": "UnitPriceSpecification",
                                     "price": 99, "priceCurrency": "USD"}}
    assert rules(product(offers=offers)) == []


def test_missing_offer_fields_are_high():
    found = rules(product(offers={"@type": "Offer"}))
    assert {"offer_missing_price", "offer_missing_priceCurrency",
            "offer_missing_availability"} <= set(found)


def test_zero_price_is_a_price():
    offers = dict(PRODUCT["offers"], price=0)
    assert rules(product(offers=offers)) == []


@pytest.mark.parametrize("value", [
    "https://schema.org/InStock", "http://schema.org/SoldOut", "OnlineOnly",
    "schema:PreSale",
])
def test_availability_forms_google_accepts(value):
    offers = dict(PRODUCT["offers"], availability=value)
    assert rules(product(offers=offers)) == []


def test_unknown_availability_lists_every_valid_value():
    report = sde.BlockReport(index=0, schema_type=None)
    sde.check_offer(dict(PRODUCT["offers"], availability="Available"), report)
    [finding] = report.findings
    assert finding.rule == "offer_unknown_availability"
    for name in sde.VALID_AVAILABILITY_NAMES:
        assert name in finding.message


def test_offer_array_is_validated():
    found = rules(product(offers=[PRODUCT["offers"], {"@type": "Offer", "price": 5}]))
    assert "offer_missing_priceCurrency" in found


# Types ----------------------------------------------------------------------

def test_type_array_runs_every_validator():
    obj = {"@type": ["Thing", "Product"], "name": "Boot"}
    assert "product_missing_image" in rules(obj)


def test_full_iri_type_is_recognised():
    assert "deprecated_type" in rules({"@type": "https://schema.org/HowTo"})


def test_nested_deprecated_type_is_flagged():
    page = {"@type": "WebPage", "mainEntity": {"@type": "FAQPage", "mainEntity": []}}
    assert rules(page) == ["deprecated_type"]


def test_nested_product_is_validated():
    item_list = {"@type": "ItemList", "itemListElement": [
        {"@type": "ListItem", "position": 1, "item": product(image=None)},
    ]}
    assert "product_missing_image" in rules(item_list)


def test_nested_publisher_is_not_held_to_organization_rules():
    article = json.loads((CHAPTER / "examples" / "article.example.json").read_text())
    article["publisher"] = {"@type": "Organization", "name": "Blog"}
    assert rules(article) == []


def test_offer_inside_product_is_validated_once():
    found = rules(product(offers={"@type": "Offer", "price": 1, "priceCurrency": "USD"}))
    assert found.count("offer_missing_availability") == 1


def test_nested_graph_is_flattened():
    block = {"@context": "https://schema.org", "@graph": [[{"@type": "HowTo"}]]}
    assert rules(block) == ["deprecated_type"]


def test_block_lists_every_top_level_type():
    report = sde.BlockReport(index=0, schema_type=None)
    for node in sde.flatten_blocks({"@graph": [PRODUCT, {"@type": "BreadcrumbList"}]}):
        sde.validate_block(node, report)
    assert report.schema_type == "Product"
    assert report.schema_types == ["Product", "BreadcrumbList"]


# Breadcrumbs ----------------------------------------------------------------

def crumbs(*items) -> dict:
    return {"@type": "BreadcrumbList", "itemListElement": list(items)}


def test_non_integer_position_is_reported_not_a_crash():
    assert rules(crumbs({"position": {"x": 1}, "name": "Home"})) == [
        "breadcrumb_invalid_position",
    ]


def test_string_and_integer_positions_collide():
    found = rules(crumbs(
        {"position": 1, "name": "Home", "item": "https://e.com/"},
        {"position": "1", "name": "Shoes"},
    ))
    assert found == ["breadcrumb_duplicate_position"]


def test_only_the_last_crumb_may_omit_item():
    assert rules(crumbs({"position": 1, "name": "Home", "item": "https://e.com/"},
                        {"position": 2, "name": "Boots"})) == []
    assert rules(crumbs({"position": 1, "name": "Home"},
                        {"position": 2, "name": "Boots"})) == ["breadcrumb_item_missing_item"]


def test_crumb_name_may_come_from_item_object():
    item = {"@id": "https://e.com/", "name": "Home"}
    assert rules(crumbs({"position": 1, "item": item})) == []


# Sanitization (Failure Mode 8) --------------------------------------------

def test_escaped_markup_is_not_flagged():
    raw = '{"@type": "Thing", "name": "A \\u003cscript\\u003e B"}'
    assert rules(json.loads(raw), raw) == []


@pytest.mark.parametrize("value", ["A <script> B", "A <!-- B"])
def test_literal_markup_in_source_is_flagged(value):
    obj = {"@type": "Thing", "name": value}
    raw = json.dumps(obj)
    assert rules(obj, raw) == ["unsanitized_user_content"]


# Extraction -----------------------------------------------------------------

def test_script_type_is_matched_case_insensitively():
    page = html('{"@type": "HowTo"}', script_type=" application/LD+JSON ")
    assert sde.extract_jsonld_blocks(page) == [(0, '{"@type": "HowTo"}')]


def test_other_script_types_are_ignored():
    assert sde.extract_jsonld_blocks(html("{}", script_type="application/json")) == []


def test_utf8_page_without_header_charset_is_not_garbled(site):
    obj = product(name="Café crème")
    body = html(json.dumps(obj, ensure_ascii=False)).replace(
        "<head>", '<head><meta charset="utf-8">'
    )
    url = site.add("/p", body.encode("utf-8"), headers=[("Content-Type", "text/html")])
    page = sde.fetch(url)
    [(_, raw)] = sde.extract_jsonld_blocks(page.body, page.charset)
    assert json.loads(raw)["name"] == "Café crème"


def test_header_charset_wins_over_detection(site):
    body = html(json.dumps({"@type": "Thing", "name": "Café"}, ensure_ascii=False))
    url = site.add("/p", body.encode("latin-1"),
                   headers=[("Content-Type", "text/html; charset=ISO-8859-1")])
    page = sde.fetch(url)
    [(_, raw)] = sde.extract_jsonld_blocks(page.body, page.charset)
    assert json.loads(raw)["name"] == "Café"


# audit() and main() ---------------------------------------------------------

def test_audit_reports_each_block(site):
    url = site.add("/p", html(json.dumps(PRODUCT), "{not json"))
    report = sde.audit(url)
    assert report.fetched and report.block_count == 2
    assert [b.findings[0].rule for b in report.blocks if b.findings] == ["invalid_json"]


def test_error_status_is_not_audited(site):
    site.add("/gone", html(json.dumps({"@type": "HowTo"})), status=410)
    report = sde.audit(site.url("/gone"))
    assert report.fetched is False and report.status_code == 410
    assert report.error == "HTTP 410" and report.blocks == []


def run_main(monkeypatch, capsys, *argv):
    monkeypatch.setattr(sys, "argv", ["structured-data-extractor.py", *argv])
    code = sde.main()
    return code, capsys.readouterr()


def test_main_exit_codes(site, monkeypatch, capsys):
    good = site.add("/good", html(json.dumps(PRODUCT)))
    bad = site.add("/bad", html(json.dumps({"@type": "FAQPage"})))

    code, out = run_main(monkeypatch, capsys, "--url", good)
    assert code == 0 and json.loads(out.out)["summary"]["urls_fetched"] == 1

    code, out = run_main(monkeypatch, capsys, "--url", bad)
    assert code == 1 and out.err.startswith("FAIL")


def test_unfetchable_url_is_not_a_pass(site, monkeypatch, capsys):
    code, out = run_main(monkeypatch, capsys, "--url", site.url("/missing"))
    assert code == 2 and out.err.startswith("ERROR")
    assert json.loads(out.out)["reports"][0]["status_code"] == 404


def test_high_finding_wins_over_fetch_error(site, monkeypatch, capsys, tmp_path):
    bad = site.add("/bad", html(json.dumps({"@type": "HowTo"})))
    urls = tmp_path / "urls.txt"
    urls.write_text(f"# list\n{site.url('/missing')}\n\n{bad}\n")
    code, _ = run_main(monkeypatch, capsys, "--urls-file", str(urls))
    assert code == 1


def test_output_file(site, monkeypatch, capsys, tmp_path):
    out_file = tmp_path / "report.json"
    url = site.add("/good", html(json.dumps(PRODUCT)))
    code, out = run_main(monkeypatch, capsys, "--url", url, "--output", str(out_file))
    assert code == 0 and out.out == ""
    assert json.loads(out_file.read_text())["summary"]["blocks_total"] == 1


@pytest.mark.parametrize("contents", [None, "# only a comment\n"])
def test_bad_urls_file_exits_two(tmp_path, monkeypatch, capsys, contents):
    path = tmp_path / "urls.txt"
    if contents is not None:
        path.write_text(contents)
    with pytest.raises(SystemExit) as exc:
        run_main(monkeypatch, capsys, "--urls-file", str(path))
    assert exc.value.code == 2
