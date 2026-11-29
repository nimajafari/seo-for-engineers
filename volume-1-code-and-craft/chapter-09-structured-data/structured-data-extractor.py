#!/usr/bin/env python3
"""
structured-data-extractor.py

Fetch a URL (or a list of URLs), extract all JSON-LD blocks from the
raw HTML response, parse each block, and validate it against a registry
of per-type rules covering Google's required-field requirements for
the schema types Chapter 9 of SEO for Engineers, Volume 1, identifies
as highest value.

This reads the raw HTTP response, so JSON-LD injected client-side (e.g.
by Google Tag Manager) is not captured. To validate JSON-LD in the
rendered DOM, use schema-consistency-checker.js in this directory, which
loads the page in a real browser.

Severity buckets:

  High severity. Invalid JSON syntax, missing required Schema.org or
  Google fields for a declared type, deprecated rich-result types,
  unsanitized HTML-significant characters in string values.

  Medium severity. Missing strongly recommended fields, missing
  sameAs on Organization or Person, availability values outside the
  Schema.org enumeration.

  Low severity. Missing optional but valuable fields.

Every typed node is checked, not just the top level: a FAQPage nested
as the mainEntity of a WebPage is still flagged, and a Product or
Recipe inside an ItemList is still validated. The sanitization check
reads the raw block text, so a value escaped as \\u003c passes and only
a literal "<script" or "<!--" in the page source is reported.

Exit codes: 0 no high-severity findings, 1 at least one high-severity
finding, 2 usage error or a URL that could not be audited (network
error or HTTP status >= 400) and no high-severity findings elsewhere.

Usage:
    python structured-data-extractor.py --url https://example.com/
    python structured-data-extractor.py --urls-file urls.txt
    python structured-data-extractor.py --url https://example.com/ --output report.json

Install:
    pip install -r requirements.txt

Reference: SEO for Engineers, Volume 1, Chapter 9.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import requests
from bs4 import BeautifulSoup
from requests.utils import get_encoding_from_headers

REQUEST_TIMEOUT_SECONDS = 20
USER_AGENT = (
    "Mozilla/5.0 (compatible; SeoForEngineersAuditor/1.0; "
    "+https://github.com/nimajafari/seo-for-engineers)"
)

# Deprecated rich-result types as of May 2026. Implementing these
# produces dead code per Chapter 9, Failure Mode 7.
DEPRECATED_TYPES = {
    "BookAction",
    "ReadAction",
    "BorrowAction",
    "Course",
    "CourseInfo",
    "ClaimReview",
    "EstimatedSalary",
    "Occupation",
    "LearningVideo",
    "LearningResource",
    "SpecialAnnouncement",
    "Vehicle",
    "Car",
    "VehicleListing",
    "PracticeProblem",
    "Quiz",
    "Question",  # In legacy FAQPage context only, flagged separately
    "FAQPage",
    "HowTo",
}

# Google's documented availability enumeration. Anything outside this
# set is a medium-severity finding.
VALID_AVAILABILITY = {
    "https://schema.org/InStock",
    "https://schema.org/OutOfStock",
    "https://schema.org/OnlineOnly",
    "https://schema.org/InStoreOnly",
    "https://schema.org/PreOrder",
    "https://schema.org/PreSale",
    "https://schema.org/BackOrder",
    "https://schema.org/SoldOut",
    "https://schema.org/Discontinued",
    "https://schema.org/LimitedAvailability",
}

# Leaf names of the availability enum, so the check accepts the
# https://, http://, and bare-name forms Google all treat as valid
# (comparing full https:// URLs alone would flag valid http:// markup).
VALID_AVAILABILITY_NAMES = {url.rsplit("/", 1)[-1] for url in VALID_AVAILABILITY}

# Currency code regex (ISO 4217).
ISO_4217_RE = re.compile(r"^[A-Z]{3}$")

# Markup that can end or confuse the surrounding <script> element. The
# check runs against the raw block text: inside the page source, a
# correctly escaped value reads \u003cscript, which JSON decodes back to
# "<script", so testing decoded values alone flags escaped markup too.
HTML_SIGNIFICANT_RE = re.compile(r"<\s*/?\s*script|<!--", re.IGNORECASE)

# Prefixes that name a Schema.org type in full ("https://schema.org/Product")
# or as a compact IRI ("schema:Product"); both mean the bare name.
SCHEMA_ORG_PREFIX_RE = re.compile(r"^(?:https?://schema\.org/|schema:)", re.IGNORECASE)

JSONLD_MIME = "application/ld+json"


@dataclass
class Finding:
    """A single issue found during validation."""

    severity: str  # "high", "medium", "low"
    rule: str
    message: str
    schema_type: str | None = None
    field: str | None = None


@dataclass
class BlockReport:
    """Validation output for a single JSON-LD block."""

    index: int
    schema_type: str | None
    schema_types: list[str] = field(default_factory=list)
    findings: list[Finding] = field(default_factory=list)
    parse_error: str | None = None


@dataclass
class PageReport:
    """Aggregate audit output for a single URL."""

    url: str
    final_url: str | None = None
    fetched: bool = False
    status_code: int | None = None
    error: str | None = None
    block_count: int = 0
    blocks: list[BlockReport] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        all_findings = [
            f for b in self.blocks for f in b.findings
        ]
        return {
            "url": self.url,
            "final_url": self.final_url,
            "fetched": self.fetched,
            "status_code": self.status_code,
            "error": self.error,
            "block_count": self.block_count,
            "blocks": [
                {
                    "index": b.index,
                    "schema_type": b.schema_type,
                    "schema_types": b.schema_types,
                    "parse_error": b.parse_error,
                    "findings": [
                        {
                            "severity": f.severity,
                            "rule": f.rule,
                            "message": f.message,
                            "schema_type": f.schema_type,
                            "field": f.field,
                        }
                        for f in b.findings
                    ],
                }
                for b in self.blocks
            ],
            "counts": {
                "high": sum(1 for f in all_findings if f.severity == "high"),
                "medium": sum(1 for f in all_findings if f.severity == "medium"),
                "low": sum(1 for f in all_findings if f.severity == "low"),
            },
        }


@dataclass
class Fetched:
    """One HTTP response, kept as bytes so the HTML parser can decode it."""

    status: int
    url: str
    body: bytes
    charset: str | None


def header_charset(content_type: str | None) -> str | None:
    """The charset parameter of a Content-Type header, if it names one.

    requests falls back to ISO-8859-1 for any text/* response without a
    charset, which garbles UTF-8 pages. Only an explicit charset is
    returned; otherwise the parser reads <meta charset> or detects it.
    """
    if not content_type or "charset" not in content_type.lower():
        return None
    return get_encoding_from_headers({"content-type": content_type})


def fetch(url: str) -> Fetched:
    """Fetch a URL, following redirects. Error statuses are returned, not raised."""
    response = requests.get(
        url,
        timeout=REQUEST_TIMEOUT_SECONDS,
        headers={"User-Agent": USER_AGENT},
        allow_redirects=True,
    )
    return Fetched(
        status=response.status_code,
        url=response.url,
        body=response.content,
        charset=header_charset(response.headers.get("Content-Type")),
    )


def is_jsonld_script(tag: Any) -> bool:
    """True for <script type="application/ld+json">, matched as browsers do.

    MIME types are case-insensitive, so "application/LD+JSON" counts.
    """
    if getattr(tag, "name", None) != "script":
        return False
    return str(tag.get("type") or "").strip().lower() == JSONLD_MIME


def extract_jsonld_blocks(
    html: str | bytes, charset: str | None = None
) -> list[tuple[int, str]]:
    """Return (index, raw_text) for each application/ld+json script."""
    if isinstance(html, bytes):
        soup = BeautifulSoup(html, "html.parser", from_encoding=charset)
    else:
        soup = BeautifulSoup(html, "html.parser")
    blocks = []
    for index, script in enumerate(soup.find_all(is_jsonld_script)):
        text = script.string or script.text or ""
        blocks.append((index, text.strip()))
    return blocks


def type_name(value: Any) -> str:
    """A @type value as a bare Schema.org name."""
    return SCHEMA_ORG_PREFIX_RE.sub("", str(value).strip())


def get_types(obj: Any) -> list[str]:
    """Every @type of a node, as bare names. @type may be a string or an array."""
    if not isinstance(obj, dict):
        return []
    t = obj.get("@type")
    values = t if isinstance(t, list) else [t]
    return [type_name(v) for v in values if isinstance(v, str) and v.strip()]


def get_type(obj: Any) -> str | None:
    """The first @type of a node, or None."""
    types = get_types(obj)
    return types[0] if types else None


def flatten_blocks(parsed: Any) -> list[dict]:
    """Flatten arrays and @graph into a list of top-level objects."""
    if isinstance(parsed, list):
        out = []
        for item in parsed:
            out.extend(flatten_blocks(item))
        return out
    if isinstance(parsed, dict):
        graph = parsed.get("@graph")
        if isinstance(graph, list):
            return flatten_blocks(graph)
        return [parsed]
    return []


def _strings_with_markup(obj: Any, path: str) -> list[tuple[str, str]]:
    found = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            found.extend(_strings_with_markup(v, f"{path}.{k}"))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            found.extend(_strings_with_markup(item, f"{path}[{i}]"))
    elif isinstance(obj, str) and HTML_SIGNIFICANT_RE.search(obj):
        found.append((path.lstrip("."), obj))
    return found


def find_unsanitized_strings(obj: Any, raw: str) -> list[tuple[str, str]]:
    """(path, value) for string values whose markup is unescaped in `raw`.

    `raw` is the block text as it appears in the page source. If it holds
    no literal "<script" or "<!--", every such value was escaped (for
    example as \\u003c) and nothing is reported.
    """
    if not HTML_SIGNIFICANT_RE.search(raw):
        return []
    return _strings_with_markup(obj, "")


def check_deprecated_type(schema_type: str, report: BlockReport) -> None:
    """Flag deprecated rich-result types from the chapter."""
    if schema_type in DEPRECATED_TYPES:
        # Question is only deprecated as the primary type of an FAQPage.
        # A Question inside a QAPage is still supported.
        if schema_type == "Question":
            return
        report.findings.append(
            Finding(
                severity="high",
                rule="deprecated_type",
                message=f"Schema type '{schema_type}' is no longer "
                f"supported by Google for rich results as of 2025-2026. "
                f"Remove this markup or replace it with a supported type.",
                schema_type=schema_type,
            )
        )


def check_product(obj: dict, report: BlockReport) -> None:
    """Validate Product against Google's required-field requirements."""
    # Google requires at minimum: name, image, and one of review,
    # aggregateRating, or offers.
    if not obj.get("name"):
        report.findings.append(
            Finding(
                severity="high",
                rule="product_missing_name",
                message="Product is missing required 'name' field.",
                schema_type="Product",
                field="name",
            )
        )

    if not obj.get("image"):
        report.findings.append(
            Finding(
                severity="high",
                rule="product_missing_image",
                message="Product is missing required 'image' field.",
                schema_type="Product",
                field="image",
            )
        )

    if not any(obj.get(f) for f in ("offers", "review", "aggregateRating")):
        report.findings.append(
            Finding(
                severity="high",
                rule="product_no_offer_or_rating",
                message="Product must have at least one of 'offers', "
                "'review', or 'aggregateRating' to be eligible for "
                "rich results.",
                schema_type="Product",
            )
        )

    # Identity fields (SKU or GTIN) help Google resolve the product.
    if not any(
        obj.get(f) for f in ("sku", "gtin", "gtin8", "gtin12", "gtin13", "gtin14", "mpn")
    ):
        report.findings.append(
            Finding(
                severity="low",
                rule="product_no_identifier",
                message="Product has no SKU, GTIN, or MPN. Without an "
                "identifier, Google must infer which product you are "
                "describing, which is less reliable.",
                schema_type="Product",
            )
        )

    # Validate nested Offer or AggregateOffer.
    offers = obj.get("offers")
    for o in offers if isinstance(offers, list) else [offers]:
        if not isinstance(o, dict):
            continue
        if "AggregateOffer" in get_types(o):
            check_aggregate_offer(o, report)
        else:
            check_offer(o, report)

    # Validate nested AggregateRating.
    rating = obj.get("aggregateRating")
    if isinstance(rating, dict):
        check_aggregate_rating(rating, report)


def price_specifications(obj: dict) -> list[dict]:
    """The Offer's priceSpecification nodes (a single object or an array)."""
    spec = obj.get("priceSpecification")
    specs = spec if isinstance(spec, list) else [spec]
    return [s for s in specs if isinstance(s, dict)]


def offer_value(obj: dict, name: str) -> Any:
    """An Offer's price or priceCurrency, read from the Offer itself or,
    as Google allows, from its priceSpecification."""
    if obj.get(name) not in (None, ""):
        return obj[name]
    for spec in price_specifications(obj):
        if spec.get(name) not in (None, ""):
            return spec[name]
    return None


def check_currency(currency: Any, schema_type: str, report: BlockReport) -> None:
    if currency and not ISO_4217_RE.match(str(currency)):
        report.findings.append(
            Finding(
                severity="high",
                rule="offer_invalid_currency",
                message=f"{schema_type} priceCurrency '{currency}' is not a "
                f"valid ISO 4217 code.",
                schema_type=schema_type,
                field="priceCurrency",
            )
        )


def check_offer(obj: dict, report: BlockReport) -> None:
    """Validate Offer against Google's required-field requirements.

    price and priceCurrency may sit on a priceSpecification instead of
    the Offer itself.
    """
    values = {
        "price": offer_value(obj, "price"),
        "priceCurrency": offer_value(obj, "priceCurrency"),
        "availability": obj.get("availability"),
    }
    for f, value in values.items():
        if value in (None, ""):
            report.findings.append(
                Finding(
                    severity="high",
                    rule=f"offer_missing_{f}",
                    message=f"Offer is missing required '{f}' field.",
                    schema_type="Offer",
                    field=f,
                )
            )

    check_currency(values["priceCurrency"], "Offer", report)

    availability = values["availability"]
    if availability and type_name(availability) not in VALID_AVAILABILITY_NAMES:
        report.findings.append(
            Finding(
                severity="medium",
                rule="offer_unknown_availability",
                message=f"Offer availability '{availability}' is not in "
                f"the Schema.org enumeration. Use one of: "
                f"{', '.join(sorted(VALID_AVAILABILITY_NAMES))}.",
                schema_type="Offer",
                field="availability",
            )
        )


def check_aggregate_offer(obj: dict, report: BlockReport) -> None:
    """Validate AggregateOffer: a price range across sellers, with
    lowPrice instead of price and no availability of its own."""
    for f in ("lowPrice", "priceCurrency"):
        if obj.get(f) in (None, ""):
            report.findings.append(
                Finding(
                    severity="high",
                    rule=f"aggregate_offer_missing_{f}",
                    message=f"AggregateOffer is missing required '{f}' field.",
                    schema_type="AggregateOffer",
                    field=f,
                )
            )
    check_currency(obj.get("priceCurrency"), "AggregateOffer", report)


def check_aggregate_rating(obj: dict, report: BlockReport) -> None:
    """Validate AggregateRating."""
    if "ratingValue" not in obj:
        report.findings.append(
            Finding(
                severity="high",
                rule="rating_missing_value",
                message="AggregateRating is missing required 'ratingValue'.",
                schema_type="AggregateRating",
                field="ratingValue",
            )
        )
    if "reviewCount" not in obj and "ratingCount" not in obj:
        report.findings.append(
            Finding(
                severity="high",
                rule="rating_missing_count",
                message="AggregateRating must have either 'reviewCount' "
                "or 'ratingCount'.",
                schema_type="AggregateRating",
            )
        )


def check_article(obj: dict, report: BlockReport, schema_type: str) -> None:
    """Validate Article-family types."""
    if not obj.get("headline"):
        report.findings.append(
            Finding(
                severity="high",
                rule="article_missing_headline",
                message=f"{schema_type} is missing required 'headline'.",
                schema_type=schema_type,
                field="headline",
            )
        )
    if not obj.get("image"):
        report.findings.append(
            Finding(
                severity="medium",
                rule="article_missing_image",
                message=f"{schema_type} is missing 'image', which Google "
                "strongly recommends.",
                schema_type=schema_type,
                field="image",
            )
        )
    if not obj.get("datePublished"):
        report.findings.append(
            Finding(
                severity="medium",
                rule="article_missing_date_published",
                message=f"{schema_type} is missing 'datePublished'.",
                schema_type=schema_type,
                field="datePublished",
            )
        )
    if not obj.get("author"):
        report.findings.append(
            Finding(
                severity="medium",
                rule="article_missing_author",
                message=f"{schema_type} is missing 'author'. Author "
                "attribution is increasingly important for E-E-A-T "
                "signals and Knowledge Graph entity resolution.",
                schema_type=schema_type,
                field="author",
            )
        )


def check_breadcrumb_list(obj: dict, report: BlockReport) -> None:
    """Validate BreadcrumbList."""
    items = obj.get("itemListElement")
    if not isinstance(items, list) or not items:
        report.findings.append(
            Finding(
                severity="high",
                rule="breadcrumb_missing_items",
                message="BreadcrumbList must have a non-empty "
                "'itemListElement' array.",
                schema_type="BreadcrumbList",
                field="itemListElement",
            )
        )
        return

    seen_positions = set()
    last = len(items) - 1
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            continue
        pos = item.get("position")
        # Positions are compared as text, so 1 and "1" are duplicates and
        # an object or array value cannot crash the set lookup.
        key = json.dumps(pos, sort_keys=True) if isinstance(pos, (dict, list)) else str(pos).strip()
        target = item.get("item")
        if pos is None:
            report.findings.append(
                Finding(
                    severity="high",
                    rule="breadcrumb_item_missing_position",
                    message=f"BreadcrumbList item at index {i} is missing "
                    "'position'.",
                    schema_type="ListItem",
                )
            )
        elif isinstance(pos, bool) or not re.fullmatch(r"[1-9]\d*", key):
            report.findings.append(
                Finding(
                    severity="high",
                    rule="breadcrumb_invalid_position",
                    message=f"BreadcrumbList item at index {i} has position "
                    f"{pos!r}; position must be a positive integer.",
                    schema_type="ListItem",
                )
            )
        elif key in seen_positions:
            report.findings.append(
                Finding(
                    severity="high",
                    rule="breadcrumb_duplicate_position",
                    message=f"BreadcrumbList has duplicate position {pos}.",
                    schema_type="ListItem",
                )
            )
        seen_positions.add(key)

        # Google requires item (the crumb's URL) on every crumb but the
        # last, and accepts the name from an item object.
        if not target and i != last:
            report.findings.append(
                Finding(
                    severity="high",
                    rule="breadcrumb_item_missing_item",
                    message=f"BreadcrumbList item at position {pos} is "
                    "missing 'item' (the crumb's URL). Only the last "
                    "crumb may omit it.",
                    schema_type="ListItem",
                )
            )

        if not item.get("name") and not (isinstance(target, dict) and target.get("name")):
            report.findings.append(
                Finding(
                    severity="high",
                    rule="breadcrumb_item_missing_name",
                    message=f"BreadcrumbList item at position {pos} is "
                    "missing 'name'.",
                    schema_type="ListItem",
                )
            )


def check_recipe(obj: dict, report: BlockReport) -> None:
    """Validate Recipe."""
    for f in ("name", "image", "recipeIngredient", "recipeInstructions"):
        if not obj.get(f):
            report.findings.append(
                Finding(
                    severity="high",
                    rule=f"recipe_missing_{f}",
                    message=f"Recipe is missing required '{f}'.",
                    schema_type="Recipe",
                    field=f,
                )
            )


def check_event(obj: dict, report: BlockReport) -> None:
    """Validate Event."""
    for f in ("name", "startDate", "location"):
        if not obj.get(f):
            report.findings.append(
                Finding(
                    severity="high",
                    rule=f"event_missing_{f}",
                    message=f"Event is missing required '{f}'.",
                    schema_type="Event",
                    field=f,
                )
            )


def check_local_business(obj: dict, report: BlockReport, schema_type: str) -> None:
    """Validate LocalBusiness and subtypes."""
    for f in ("name", "address"):
        if not obj.get(f):
            report.findings.append(
                Finding(
                    severity="high",
                    rule=f"localbusiness_missing_{f}",
                    message=f"{schema_type} is missing required '{f}'.",
                    schema_type=schema_type,
                    field=f,
                )
            )

    if not obj.get("telephone") and not obj.get("url"):
        report.findings.append(
            Finding(
                severity="medium",
                rule="localbusiness_no_contact",
                message=f"{schema_type} has neither 'telephone' nor 'url'. "
                "At least one contact mechanism is recommended.",
                schema_type=schema_type,
            )
        )


def check_organization(obj: dict, report: BlockReport) -> None:
    """Validate Organization."""
    if not obj.get("name"):
        report.findings.append(
            Finding(
                severity="high",
                rule="organization_missing_name",
                message="Organization is missing required 'name'.",
                schema_type="Organization",
                field="name",
            )
        )
    if not obj.get("url"):
        report.findings.append(
            Finding(
                severity="medium",
                rule="organization_missing_url",
                message="Organization is missing 'url', which helps Google "
                "resolve the entity.",
                schema_type="Organization",
                field="url",
            )
        )
    if not obj.get("sameAs"):
        report.findings.append(
            Finding(
                severity="medium",
                rule="organization_missing_same_as",
                message="Organization is missing 'sameAs'. Links to "
                "Wikipedia, Wikidata, LinkedIn, and official social "
                "profiles help Google resolve the entity to the "
                "Knowledge Graph.",
                schema_type="Organization",
                field="sameAs",
            )
        )


def check_video_object(obj: dict, report: BlockReport) -> None:
    """Validate VideoObject."""
    for f in ("name", "description", "thumbnailUrl", "uploadDate"):
        if not obj.get(f):
            report.findings.append(
                Finding(
                    severity="high",
                    rule=f"video_missing_{f}",
                    message=f"VideoObject is missing required '{f}'.",
                    schema_type="VideoObject",
                    field=f,
                )
            )


# Type-name (including subtype) to validator function.
LOCAL_BUSINESS_SUBTYPES = {
    "LocalBusiness", "Restaurant", "Store", "MedicalBusiness", "MedicalClinic",
    "LegalService", "FinancialService", "AutomotiveBusiness", "ChildCare",
    "DryCleaningOrLaundry", "EmergencyService", "EmploymentAgency",
    "EntertainmentBusiness", "FoodEstablishment", "GovernmentOffice",
    "HealthAndBeautyBusiness", "HomeAndConstructionBusiness", "LodgingBusiness",
    "ProfessionalService", "RadioStation", "RealEstateAgent", "RecyclingCenter",
    "SelfStorage", "ShoppingCenter", "SportsActivityLocation", "TelevisionStation",
    "TouristInformationCenter", "TravelAgency",
}

ARTICLE_TYPES = {"Article", "NewsArticle", "BlogPosting", "TechArticle"}

# Types that earn a rich result in their own right and so are validated
# wherever they appear, including nested (a Product in an ItemList, a
# VideoObject inside an Article). Supporting types such as Organization
# (an Article's publisher) or Offer (validated by its Product) are only
# validated at the top level.
NESTED_RICH_RESULT_TYPES = ARTICLE_TYPES | {"Product", "Recipe", "Event", "VideoObject"}


def run_validators(obj: dict, schema_type: str, report: BlockReport) -> None:
    if schema_type == "Product":
        check_product(obj, report)
    elif schema_type in ARTICLE_TYPES:
        check_article(obj, report, schema_type)
    elif schema_type == "BreadcrumbList":
        check_breadcrumb_list(obj, report)
    elif schema_type == "Recipe":
        check_recipe(obj, report)
    elif schema_type == "Event":
        check_event(obj, report)
    elif schema_type in LOCAL_BUSINESS_SUBTYPES:
        check_local_business(obj, report, schema_type)
    elif schema_type == "Organization":
        check_organization(obj, report)
    elif schema_type == "VideoObject":
        check_video_object(obj, report)
    elif schema_type == "Offer":
        check_offer(obj, report)
    elif schema_type == "AggregateOffer":
        check_aggregate_offer(obj, report)
    elif schema_type == "AggregateRating":
        check_aggregate_rating(obj, report)


def validate_block(obj: dict, report: BlockReport, nested: bool = False) -> None:
    """Validate one JSON-LD node, then every typed node nested inside it.

    Every node is checked for deprecated types. Top-level nodes get every
    validator for each of their @type values; nested nodes only those in
    NESTED_RICH_RESULT_TYPES.
    """
    types = get_types(obj)
    if not nested:
        report.schema_types.extend(types)
        if report.schema_type is None and types:
            report.schema_type = types[0]

    for schema_type in types:
        check_deprecated_type(schema_type, report)
        if not nested or schema_type in NESTED_RICH_RESULT_TYPES:
            run_validators(obj, schema_type, report)

    for value in obj.values():
        for child in value if isinstance(value, list) else [value]:
            if isinstance(child, dict):
                validate_block(child, report, nested=True)


def check_sanitization(parsed: Any, raw: str, report: BlockReport) -> None:
    """Flag string values whose script markup is unescaped in the page source."""
    for path, _value in find_unsanitized_strings(parsed, raw):
        report.findings.append(
            Finding(
                severity="high",
                rule="unsanitized_user_content",
                message=f"Field '{path}' contains script-tag-like markup "
                f"that is not escaped in the page source. This is the XSS "
                f"pattern from Failure Mode 8. Sanitize by escaping < as "
                f"\\u003c when serializing.",
                schema_type=report.schema_type,
                field=path,
            )
        )


def audit(url: str) -> PageReport:
    """Run the full audit for a URL."""
    report = PageReport(url=url)
    try:
        page = fetch(url)
    except requests.RequestException as exc:
        report.error = str(exc)
        return report
    report.status_code = page.status
    report.final_url = page.url
    if page.status >= 400:
        # An error page's markup is not what Google indexes.
        report.error = f"HTTP {page.status}"
        return report
    report.fetched = True

    raw_blocks = extract_jsonld_blocks(page.body, page.charset)
    report.block_count = len(raw_blocks)

    for index, raw in raw_blocks:
        block_report = BlockReport(index=index, schema_type=None)
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            block_report.parse_error = f"{exc.__class__.__name__}: {exc}"
            block_report.findings.append(
                Finding(
                    severity="high",
                    rule="invalid_json",
                    message=f"JSON-LD block {index} is not valid JSON: {exc}",
                )
            )
            report.blocks.append(block_report)
            continue

        # The block may be a single object, an array, or have @graph.
        flat = flatten_blocks(parsed)
        for obj in flat:
            if isinstance(obj, dict):
                validate_block(obj, block_report)
        check_sanitization(parsed, raw, block_report)

        report.blocks.append(block_report)

    return report


def read_urls(path: str) -> list[str]:
    """URLs from a newline-separated file; blanks and # comments skipped."""
    text = Path(path).read_text(encoding="utf-8")
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def status_label(report: PageReport) -> str:
    """OK, FAIL (high findings), or ERROR (not audited)."""
    if not report.fetched:
        return "ERROR"
    return "FAIL" if report.to_dict()["counts"]["high"] else "OK"


def exit_code(reports: list[PageReport]) -> int:
    """1 if any high finding, else 2 if any URL was not audited, else 0."""
    labels = [status_label(r) for r in reports]
    if "FAIL" in labels:
        return 1
    if "ERROR" in labels:
        return 2
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--url", help="Single URL to audit.")
    source.add_argument(
        "--urls-file",
        help="Newline-separated list of URLs.",
    )
    parser.add_argument(
        "--output",
        help="Optional path to write JSON output to. Defaults to stdout.",
    )
    args = parser.parse_args()

    if args.url:
        urls = [args.url]
    else:
        try:
            urls = read_urls(args.urls_file)
        except (OSError, UnicodeDecodeError) as exc:
            parser.error(f"cannot read --urls-file {args.urls_file}: {exc}")
        if not urls:
            parser.error(f"--urls-file {args.urls_file} lists no URLs")

    reports = []
    for url in urls:
        report = audit(url)
        reports.append(report)
        counts = report.to_dict()["counts"]
        detail = f"error={report.error}" if report.error else (
            f"blocks={report.block_count} "
            f"h={counts['high']} m={counts['medium']} l={counts['low']}"
        )
        print(f"{status_label(report)}\t{url}\t{detail}", file=sys.stderr)

    dicts = [r.to_dict() for r in reports]
    out = {
        "reports": dicts,
        "summary": {
            "urls_audited": len(reports),
            "urls_fetched": sum(1 for r in reports if r.fetched),
            "blocks_total": sum(r.block_count for r in reports),
            "high_severity_total": sum(d["counts"]["high"] for d in dicts),
            "medium_severity_total": sum(d["counts"]["medium"] for d in dicts),
            "low_severity_total": sum(d["counts"]["low"] for d in dicts),
        },
    }

    output_text = json.dumps(out, indent=2)
    if args.output:
        Path(args.output).write_text(output_text, encoding="utf-8")
        print(f"Report written to {args.output}", file=sys.stderr)
    else:
        print(output_text)

    return exit_code(reports)


if __name__ == "__main__":
    sys.exit(main())
