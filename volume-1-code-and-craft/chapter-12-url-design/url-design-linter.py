#!/usr/bin/env python3
"""
url-design-linter.py

Validate a population of URLs against the URL design rules Chapter
12 of SEO for Engineers, Volume 1, establishes as engineering
standards.

Checks performed against every URL.

  1. Case. Path must be lowercase (percent-escapes such as %C3%A9
     do not count).
  2. Trailing slash. Must match the configured convention. Paths
     ending in a file name (/feed.xml) are exempt from "require".
  3. Insignificant query parameters. Tracking, session, and display
     parameters must not appear in canonical URLs.
  4. Reserved slugs. Path segments matching reserved keywords are
     flagged.
  5. URL length. URLs over the configured threshold are flagged.
  6. Encoded character density. URLs with a high percentage of
     percent-encoded characters are flagged.
  7. Deep nesting. URLs over the configured path-depth threshold
     are flagged.

Usage:
    python url-design-linter.py --sitemap <url>
    python url-design-linter.py --urls urls.txt
    python url-design-linter.py --sitemap <url> --trailing-slash require
    python url-design-linter.py --sitemap <url> --output report.json

Sitemaps may be gzipped (.xml.gz) or omit the sitemap namespace.

Exit codes:
    0  no errors (warnings allowed)
    1  at least one error
    2  usage error, the sitemap or URL file could not be read or lists
       no URLs, or a child sitemap could not be read (and no errors)

Install:
    pip install -r requirements.txt

Reference: SEO for Engineers, Volume 1, Chapter 12.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests
from lxml import etree

REQUEST_TIMEOUT_SECONDS = 30
MAX_SITEMAP_INDEX_DEPTH = 3
USER_AGENT = (
    "Mozilla/5.0 (compatible; SeoForEngineersAuditor/1.0; "
    "+https://github.com/nimajafari/seo-for-engineers)"
)

DEFAULT_MAX_LENGTH = 2048
DEFAULT_MAX_DEPTH = 8
DEFAULT_ENCODED_DENSITY_THRESHOLD = 0.20  # 20% percent-encoded chars

# Default insignificant query parameters: the chapter's
# INSIGNIFICANT_PARAMS set (url-normalization.example.py) plus the
# display parameters that never belong in a canonical URL.
DEFAULT_INSIGNIFICANT_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term",
    "utm_content", "fbclid", "gclid", "msclkid", "ref",
    "sessionid", "sid", "source", "mc_cid", "mc_eid",
    "_ga", "_gl", "yclid", "scid",
    "sort", "order", "view", "display",
})

PERCENT_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}")
FILE_EXTENSION = re.compile(r"\.[A-Za-z0-9]{1,8}$")

DEFAULT_RESERVED_SLUGS = frozenset({
    "admin", "api", "static", "assets", "login", "logout", "register",
    "search", "feed", "sitemap", "robots", "favicon", "null",
    "undefined", "new", "edit", "delete", "settings", "profile",
    "account", "help", "support", "about", "contact", "privacy",
    "terms", "status", "health", "metrics",
})


class InputError(Exception):
    """The URL source (sitemap or file) could not be read."""


def _local(tag: Any) -> str:
    """Element name without its namespace ('' for comments and PIs)."""
    return etree.QName(tag).localname if isinstance(tag, str) else ""


def _child_locs(elem: Any, wrapper: str) -> list[str]:
    """The <loc> text of each <wrapper> child (url or sitemap)."""
    locs = []
    for child in elem:
        if _local(child.tag) != wrapper:
            continue
        for loc in child:
            if _local(loc.tag) == "loc" and (loc.text or "").strip():
                locs.append(loc.text.strip())
                break
    return locs


def fetch_sitemap_content(source: str) -> bytes:
    """Fetch a sitemap from a URL or read it from a local path, and
    decompress it if it is gzipped."""
    if source.startswith(("http://", "https://")):
        try:
            response = requests.get(
                source,
                timeout=REQUEST_TIMEOUT_SECONDS,
                headers={"User-Agent": USER_AGENT},
            )
        except requests.RequestException as exc:
            raise InputError(f"could not fetch {source}: {exc}") from exc
        if response.status_code != 200:
            raise InputError(f"{source} returned HTTP {response.status_code}")
        content = response.content
    else:
        try:
            content = Path(source).read_bytes()
        except OSError as exc:
            raise InputError(f"could not read {source}: {exc}") from exc
    if content[:2] == b"\x1f\x8b":
        try:
            content = gzip.decompress(content)
        except (OSError, EOFError) as exc:
            raise InputError(f"{source} is not valid gzip: {exc}") from exc
    return content


def parse_sitemap_urls(
    source: str,
    depth: int = 0,
    errors: list[str] | None = None,
    _seen: set[str] | None = None,
) -> list[str]:
    """Parse a sitemap (or sitemap index) and return the URL list.

    A sitemap that cannot be read raises InputError at the top level.
    Below it, the failure is appended to `errors` and the rest of the
    index is still read. Sitemaps without the sitemap namespace and
    gzipped sitemaps are accepted.
    """
    if errors is None:
        errors = []
    if _seen is None:
        _seen = set()
    _seen.add(source)

    # Sitemaps may come from untrusted URLs: no entity expansion, no
    # network access while parsing.
    parser = etree.XMLParser(
        resolve_entities=False, no_network=True, dtd_validation=False
    )
    try:
        root = etree.fromstring(fetch_sitemap_content(source), parser=parser)
    except etree.XMLSyntaxError as exc:
        raise InputError(f"{source} is not valid XML: {exc}") from exc
    kind = _local(root.tag)

    if kind == "sitemapindex":
        urls: list[str] = []
        for loc in _child_locs(root, "sitemap"):
            if loc in _seen:
                continue
            if depth + 1 > MAX_SITEMAP_INDEX_DEPTH:
                errors.append(f"sitemap index nesting too deep; {loc} was not read")
                continue
            try:
                urls.extend(parse_sitemap_urls(loc, depth + 1, errors, _seen))
            except InputError as exc:
                errors.append(str(exc))
        return urls
    if kind == "urlset":
        return _child_locs(root, "url")
    raise InputError(f"{source} is not a sitemap (root element <{kind}>)")


def read_url_file(path: str) -> list[str]:
    """One URL per line; blank lines and # comments are skipped."""
    try:
        text = Path(path).read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise InputError(f"could not read {path}: {exc}") from exc
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def check_case(url: str, parsed) -> list[dict[str, str]]:
    """Path must be lowercase. Query string values may be case-sensitive.
    Percent-escapes are ignored: RFC 3986 recommends uppercase hex
    digits, so /caf%C3%A9 is a lowercase path."""
    issues = []
    path = parsed.path
    letters = PERCENT_ESCAPE.sub("", path)
    if letters != letters.lower():
        issues.append({
            "severity": "error",
            "rule": "mixed_case_path",
            "message": (
                f"Path contains uppercase characters, {path}. Mixed case "
                "creates duplicate-content variants on case-sensitive "
                "filesystems."
            ),
        })
    return issues


def check_trailing_slash(
    url: str, parsed, convention: str
) -> list[dict[str, str]]:
    """Path must match the configured trailing-slash convention."""
    issues = []
    path = parsed.path
    if path == "/" or path == "":
        return issues  # Root is always allowed to have trailing slash

    has_trailing = path.endswith("/")
    # Files (/feed.xml, /logo.png) never take a trailing slash.
    is_file = FILE_EXTENSION.search(path.rsplit("/", 1)[-1]) is not None
    if convention == "require" and not has_trailing and not is_file:
        issues.append({
            "severity": "error",
            "rule": "missing_trailing_slash",
            "message": (
                f"URL {url} lacks a trailing slash, but the convention "
                "requires one."
            ),
        })
    elif convention == "forbid" and has_trailing:
        issues.append({
            "severity": "error",
            "rule": "unwanted_trailing_slash",
            "message": (
                f"URL {url} has a trailing slash, but the convention "
                "forbids one."
            ),
        })
    return issues


def check_insignificant_params(
    url: str, parsed, insignificant: frozenset
) -> list[dict[str, str]]:
    """Tracking and display parameters must not appear in canonical URLs."""
    issues = []
    if not parsed.query:
        return issues
    params = parse_qs(parsed.query, keep_blank_values=True)
    found = [k for k in params if k.lower() in insignificant]
    if found:
        issues.append({
            "severity": "error",
            "rule": "insignificant_params_in_canonical",
            "message": (
                f"URL {url} contains insignificant query parameters: "
                f"{', '.join(found)}. These should be stripped from "
                "canonical URLs, sitemap entries, and internal links."
            ),
        })
    return issues


def check_reserved_slugs(
    url: str, parsed, reserved: frozenset
) -> list[dict[str, str]]:
    """Path segments matching reserved keywords are likely routing collisions."""
    issues = []
    segments = [s for s in parsed.path.split("/") if s]
    for seg in segments:
        # Strip any trailing extension before comparison.
        base = seg.split(".")[0].lower()
        if base in reserved:
            issues.append({
                "severity": "warning",
                "rule": "reserved_slug_in_path",
                "message": (
                    f"URL {url} contains path segment '{seg}' which matches "
                    "a reserved keyword. This may collide with application "
                    "routes."
                ),
            })
    return issues


def check_length(url: str, max_length: int) -> list[dict[str, str]]:
    """URLs over the configured length threshold are flagged."""
    issues = []
    if len(url) > max_length:
        issues.append({
            "severity": "warning",
            "rule": "url_too_long",
            "message": (
                f"URL is {len(url)} characters, exceeding the threshold of "
                f"{max_length}. Long URLs are harder to share, more likely "
                "to be truncated by some clients, and often indicate that "
                "the URL is encoding too much information."
            ),
        })
    return issues


def check_encoded_density(
    url: str, threshold: float
) -> list[dict[str, str]]:
    """High percent-encoding density suggests a slug-generation bug."""
    issues = []
    if "%" not in url:
        return issues
    encoded_chars = url.count("%") * 3  # Each %XX is 3 chars
    density = encoded_chars / len(url) if len(url) > 0 else 0
    if density > threshold:
        issues.append({
            "severity": "warning",
            "rule": "high_encoded_density",
            "message": (
                f"URL {url} is {density:.0%} percent-encoded characters. "
                "High encoding density often indicates that slug "
                "generation is preserving characters that should be "
                "transliterated or stripped."
            ),
        })
    return issues


def check_depth(
    url: str, parsed, max_depth: int
) -> list[dict[str, str]]:
    """Deep paths are fragile, taxonomy changes break them."""
    issues = []
    segments = [s for s in parsed.path.split("/") if s]
    if len(segments) > max_depth:
        issues.append({
            "severity": "warning",
            "rule": "deep_path_nesting",
            "message": (
                f"URL has {len(segments)} path segments. Deep nesting "
                "creates fragile URLs that break when the hierarchy is "
                "reorganized."
            ),
        })
    return issues


def lint_url(
    url: str,
    trailing_slash: str,
    max_length: int,
    max_depth: int,
    encoded_density_threshold: float,
    insignificant: frozenset,
    reserved: frozenset,
) -> list[dict[str, str]]:
    """Run all checks against a single URL."""
    try:
        parsed = urlparse(url)
    except Exception as exc:
        return [{
            "severity": "error",
            "rule": "parse_failed",
            "message": f"URL {url} could not be parsed, {exc}",
        }]

    issues: list[dict[str, str]] = []
    issues.extend(check_case(url, parsed))
    issues.extend(check_trailing_slash(url, parsed, trailing_slash))
    issues.extend(check_insignificant_params(url, parsed, insignificant))
    issues.extend(check_reserved_slugs(url, parsed, reserved))
    issues.extend(check_length(url, max_length))
    issues.extend(check_encoded_density(url, encoded_density_threshold))
    issues.extend(check_depth(url, parsed, max_depth))

    # Attach the URL to every issue for the report.
    for issue in issues:
        issue["url"] = url

    return issues


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {value}")
    return number


def density(value: str) -> float:
    number = float(value)
    if not 0 < number <= 1:
        raise argparse.ArgumentTypeError(f"must be between 0 and 1, got {value}")
    return number


def exit_code(issues: list[dict[str, str]], load_errors: list[str]) -> int:
    """1 for any error, else 2 if part of the input could not be read,
    else 0."""
    if any(i["severity"] == "error" for i in issues):
        return 1
    return 2 if load_errors else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--sitemap",
        help="Sitemap URL or local file path. Sitemap indexes are followed.",
    )
    source.add_argument(
        "--urls",
        help="Path to a file containing one URL per line.",
    )
    parser.add_argument(
        "--trailing-slash",
        default="forbid",
        choices=["require", "forbid", "skip"],
        help="Trailing slash convention. Default, forbid.",
    )
    parser.add_argument(
        "--max-length",
        type=positive_int,
        default=DEFAULT_MAX_LENGTH,
        help=f"Maximum URL length. Default, {DEFAULT_MAX_LENGTH}.",
    )
    parser.add_argument(
        "--max-depth",
        type=positive_int,
        default=DEFAULT_MAX_DEPTH,
        help=f"Maximum path-segment depth. Default, {DEFAULT_MAX_DEPTH}.",
    )
    parser.add_argument(
        "--encoded-density",
        type=density,
        default=DEFAULT_ENCODED_DENSITY_THRESHOLD,
        help=(
            "Percent-encoded character density threshold (0.0 to 1.0). "
            f"Default, {DEFAULT_ENCODED_DENSITY_THRESHOLD}."
        ),
    )
    parser.add_argument(
        "--output",
        help="Write the JSON report to this path instead of stdout.",
    )
    args = parser.parse_args()

    load_errors: list[str] = []
    try:
        if args.sitemap:
            urls = parse_sitemap_urls(args.sitemap, errors=load_errors)
        else:
            urls = read_url_file(args.urls)
    except InputError as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 2
    for error in load_errors:
        print(f"WARN: {error}", file=sys.stderr)
    print(f"Loaded {len(urls)} URLs for linting.", file=sys.stderr)
    if not urls:
        print("FATAL: no URLs to lint.", file=sys.stderr)
        return 2

    all_issues: list[dict[str, str]] = []
    for url in urls:
        all_issues.extend(lint_url(
            url,
            trailing_slash=args.trailing_slash,
            max_length=args.max_length,
            max_depth=args.max_depth,
            encoded_density_threshold=args.encoded_density,
            insignificant=DEFAULT_INSIGNIFICANT_PARAMS,
            reserved=DEFAULT_RESERVED_SLUGS,
        ))

    errors = [i for i in all_issues if i["severity"] == "error"]
    warnings = [i for i in all_issues if i["severity"] == "warning"]

    # Group rule counts for the summary.
    rule_counts: dict[str, int] = defaultdict(int)
    for issue in all_issues:
        rule_counts[issue["rule"]] += 1

    report: dict[str, Any] = {
        "urls_checked": len(urls),
        "error_count": len(errors),
        "warning_count": len(warnings),
        "unreadable_sitemaps": load_errors,
        "issues_by_rule": dict(rule_counts),
        "issues": all_issues,
    }

    output_text = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).write_text(output_text, encoding="utf-8")
        print(f"Report written to {args.output}", file=sys.stderr)

    # Console summary.
    print(
        f"\nResult, {len(errors)} errors, {len(warnings)} warnings "
        f"across {len(urls)} URLs.",
        file=sys.stderr,
    )
    print("By rule:", file=sys.stderr)
    for rule, count in sorted(rule_counts.items(), key=lambda x: -x[1]):
        print(f"  {rule}, {count}", file=sys.stderr)
    if len(all_issues) > 0:
        print("\nFirst issues:", file=sys.stderr)
        for issue in all_issues[:15]:
            prefix = "ERROR" if issue["severity"] == "error" else "WARN "
            print(
                f"  {prefix} {issue['rule']}, {issue.get('url', '')}",
                file=sys.stderr,
            )
        if len(all_issues) > 15:
            print(
                f"  ... and {len(all_issues) - 15} more.",
                file=sys.stderr,
            )

    if not args.output:
        print(output_text)

    return exit_code(all_issues, load_errors)


if __name__ == "__main__":
    sys.exit(main())
