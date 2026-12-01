#!/usr/bin/env python3
"""
hreflang-validator.py

Validate hreflang annotations in a sitemap (or sitemap index) against
the five rules Chapter 11 of SEO for Engineers, Volume 1, identifies
as non-negotiable.

  1. Bidirectional confirmation. Every declaration A -> B must have a
     corresponding declaration B -> A.
  2. Self-reference. Every URL must include a hreflang annotation
     pointing to itself.
  3. ISO 639-1 / ISO 3166-1 Alpha-2 codes. Every hreflang value must
     be 'x-default' or an ISO 639-1 language code, with an optional
     script subtag (e.g. zh-Hant) and an optional region that is an
     ISO 3166-1 Alpha-2 code or a 3-digit UN M.49 code (e.g. es-419).
     Codes are checked against the real lists, so 'en-uk' and 'jp'
     are errors, while 'uk' (Ukrainian) is accepted.
  4. x-default presence. Recommended per cluster. Warning by default,
     promotable to error with --require-x-default.
  5. Live URL verification (optional, with --check-urls). Every URL
     declared in any hreflang annotation must return HTTP 200 without
     a redirect. A URL used only as x-default may redirect (Google
     documents x-default for auto-redirecting locale selectors), so
     that is a warning.

The parser also reports one hreflang code mapped to two different
URLs for the same page, and hrefs that are not absolute http(s) URLs.

Usage:
    python hreflang-validator.py --sitemap sitemap.xml
    python hreflang-validator.py --sitemap https://example.com/sitemap.xml
    python hreflang-validator.py --sitemap <url> --check-urls
    python hreflang-validator.py --sitemap <url> --require-x-default

Sitemaps may be gzipped (.xml.gz) and may omit the sitemap namespace.

Exit codes:
    0  no errors
    1  at least one error
    2  usage error, the top-level sitemap could not be read, or the
       only problems are unverified ones (a child sitemap or a live URL
       could not be fetched)

Install:
    pip install -r requirements.txt

Reference: SEO for Engineers, Volume 1, Chapter 11.
"""

from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import requests
from lxml import etree

REQUEST_TIMEOUT_SECONDS = 30
MAX_SITEMAP_INDEX_DEPTH = 3
LIVE_CHECK_WORKERS = 8
USER_AGENT = (
    "Mozilla/5.0 (compatible; SeoForEngineersAuditor/1.0; "
    "+https://github.com/nimajafari/seo-for-engineers)"
)

# x-default, or language[-script][-region]. The hreflang value is
# lower-cased before matching, so the pattern is all lowercase.
HREFLANG_PATTERN = re.compile(
    r"^(?:x-default|(?P<lang>[a-z]{2})(?:-(?P<script>[a-z]{4}))?"
    r"(?:-(?P<region>[a-z]{2}|[0-9]{3}))?)$"
)

# ISO 639-1 (two-letter) language codes.
ISO_639_1 = frozenset("""
aa ab ae af ak am an ar as av ay az ba be bg bi bm bn bo br bs ca ce ch co
cr cs cu cv cy da de dv dz ee el en eo es et eu fa ff fi fj fo fr fy ga gd
gl gn gu gv ha he hi ho hr ht hu hy hz ia id ie ig ii ik io is it iu ja jv
ka kg ki kj kk kl km kn ko kr ks ku kv kw ky la lb lg li ln lo lt lu lv mg
mh mi mk ml mn mr ms mt my na nb nd ne ng nl nn no nr nv ny oc oj om or os
pa pi pl ps pt qu rm rn ro ru rw sa sc sd se sg sh si sk sl sm sn so sq sr
ss st su sv sw ta te tg th ti tk tl tn to tr ts tt tw ty ug uk ur uz ve vi
vo wa wo xh yi yo za zh zu
""".split())  # noqa: SIM905

# ISO 3166-1 Alpha-2 country codes, lowercase.
ISO_3166_1 = frozenset("""
ad ae af ag ai al am ao aq ar as at au aw ax az ba bb bd be bf bg bh bi bj
bl bm bn bo bq br bs bt bv bw by bz ca cc cd cf cg ch ci ck cl cm cn co cr
cu cv cw cx cy cz de dj dk dm do dz ec ee eg eh er es et fi fj fk fm fo fr
ga gb gd ge gf gg gh gi gl gm gn gp gq gr gs gt gu gw gy hk hm hn hr ht hu
id ie il im in io iq ir is it je jm jo jp ke kg kh ki km kn kp kr kw ky kz
la lb lc li lk lr ls lt lu lv ly ma mc md me mf mg mh mk ml mm mn mo mp mq
mr ms mt mu mv mw mx my mz na nc ne nf ng ni nl no np nr nu nz om pa pe pf
pg ph pk pl pm pn pr ps pt pw py qa re ro rs ru rw sa sb sc sd se sg sh si
sj sk sl sm sn so sr ss st sv sx sy sz tc td tf tg th tj tk tl tm tn to tr
tt tv tw tz ua ug um us uy uz va vc ve vg vi vn vu wf ws ye yt za zm zw
""".split())  # noqa: SIM905

# Country codes and retired codes that people put where a language
# code belongs. None of these is a current ISO 639-1 code.
LANGUAGE_HINTS = {
    "cn": "zh (Chinese); cn is the country code for China",
    "jp": "ja (Japanese); jp is the country code for Japan",
    "gr": "el (Greek); gr is the country code for Greece",
    "cz": "cs (Czech); cz is the country code for Czechia",
    "dk": "da (Danish); dk is the country code for Denmark",
    "us": "en (English); us is a country code",
    "iw": "he (Hebrew); iw is the retired code",
    "in": "id (Indonesian); in is the retired code",
    "ji": "yi (Yiddish); ji is the retired code",
}

# Valid ISO 639-1 codes that are usually a mistake for something else.
SUSPICIOUS_LANGUAGES = {
    "kr": "kr is Kanuri; Korean is ko (KR is the country code for South Korea)",
}

REGION_HINTS = {
    "uk": "gb (United Kingdom); uk is not an ISO 3166-1 code",
    "eu": "a country code; hreflang has no European Union region",
}


class InputError(Exception):
    """The sitemap could not be read or parsed."""


def issue(severity: str, rule: str, message: str) -> dict[str, str]:
    return {"severity": severity, "rule": rule, "message": message}


def _local(tag: Any) -> str:
    """Element name without its namespace ('' for comments and PIs)."""
    return etree.QName(tag).localname if isinstance(tag, str) else ""


def _children(elem: Any, name: str) -> list[Any]:
    return [c for c in elem if _local(c.tag) == name]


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


def _parse_xml(source: str, content: bytes) -> Any:
    # Sitemaps come from arbitrary, possibly untrusted URLs. Disable
    # entity resolution and network access so a hostile sitemap cannot
    # mount an XXE or billion-laughs entity-expansion attack.
    parser = etree.XMLParser(
        resolve_entities=False, no_network=True, dtd_validation=False
    )
    try:
        root = etree.fromstring(content, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise InputError(f"{source} is not valid XML: {exc}") from exc
    if _local(root.tag) not in ("urlset", "sitemapindex"):
        raise InputError(
            f"{source} is not a sitemap (root element <{_local(root.tag)}>)"
        )
    return root


def _add_alternate(
    hreflang_map: dict[str, dict[str, str]],
    page: str,
    code: str,
    href: str,
    issues: list[dict[str, str]],
) -> None:
    existing = hreflang_map[page].get(code)
    if existing is not None and existing != href:
        issues.append(
            issue(
                "error",
                "conflicting_hreflang",
                f"{page} declares hreflang={code} twice, for {existing} and "
                f"{href}. Search engines may ignore both.",
            )
        )
        return
    hreflang_map[page][code] = href


def parse_sitemap(
    source: str,
    depth: int = 0,
    issues: list[dict[str, str]] | None = None,
    _seen: set[str] | None = None,
) -> dict[str, dict[str, str]]:
    """
    Parse a sitemap and extract hreflang annotations.

    Returns a mapping from each URL to its declared alternates:
        { "https://example.com/en/page": { "en": "https://...",
                                            "de": "https://..." } }

    Sitemap indexes are followed recursively up to
    MAX_SITEMAP_INDEX_DEPTH. A sitemap that cannot be read raises
    InputError at the top level; below it, the failure is appended to
    `issues` as an 'unverified' finding and the rest is still parsed.
    Problems found while parsing (conflicting codes, relative hrefs)
    are appended to `issues` too.
    """
    if issues is None:
        issues = []
    if _seen is None:
        _seen = set()
    _seen.add(source)

    root = _parse_xml(source, fetch_sitemap_content(source))
    hreflang_map: dict[str, dict[str, str]] = defaultdict(dict)

    if _local(root.tag) == "sitemapindex":
        for child in _children(root, "sitemap"):
            locs = _children(child, "loc")
            loc = (locs[0].text or "").strip() if locs else ""
            if not loc or loc in _seen:
                continue
            if depth + 1 > MAX_SITEMAP_INDEX_DEPTH:
                issues.append(
                    issue(
                        "unverified",
                        "sitemap_depth_exceeded",
                        f"Sitemap index nesting deeper than "
                        f"{MAX_SITEMAP_INDEX_DEPTH} levels; {loc} was not read.",
                    )
                )
                continue
            try:
                child_map = parse_sitemap(loc, depth + 1, issues, _seen)
            except InputError as exc:
                issues.append(issue("unverified", "sitemap_unreadable", str(exc)))
                continue
            for url, alternates in child_map.items():
                for code, href in alternates.items():
                    _add_alternate(hreflang_map, url, code, href, issues)
        return dict(hreflang_map)

    for url_elem in _children(root, "url"):
        locs = _children(url_elem, "loc")
        page = (locs[0].text or "").strip() if locs else ""
        if not page:
            continue
        for link in _children(url_elem, "link"):
            rels = (link.get("rel") or "").lower().split()
            code = (link.get("hreflang") or "").strip().lower()
            href = (link.get("href") or "").strip()
            if "alternate" not in rels or not code or not href:
                continue
            if not href.startswith(("http://", "https://")):
                issues.append(
                    issue(
                        "error",
                        "href_not_absolute",
                        f"{page} declares hreflang={code} -> '{href}'. "
                        "Sitemap hreflang URLs must be absolute.",
                    )
                )
                continue
            _add_alternate(hreflang_map, page, code, href, issues)

    return dict(hreflang_map)


def validate_bidirectional(
    hreflang_map: dict[str, dict[str, str]],
) -> list[dict[str, str]]:
    """
    Validate that every hreflang declaration has a corresponding
    return declaration.
    """
    issues: list[dict[str, str]] = []
    for source_url, alternates in hreflang_map.items():
        for lang, target_url in alternates.items():
            if lang == "x-default":
                continue
            if target_url == source_url:
                continue  # self-reference handled separately
            if target_url not in hreflang_map:
                issues.append(
                    issue(
                        "error",
                        "missing_target_entry",
                        f"{source_url} declares hreflang={lang} -> "
                        f"{target_url}, but {target_url} has no hreflang "
                        "annotations of its own.",
                    )
                )
                continue
            target_alternates = hreflang_map[target_url]
            if not any(href == source_url for href in target_alternates.values()):
                issues.append(
                    issue(
                        "error",
                        "missing_return_link",
                        f"{source_url} declares hreflang={lang} -> "
                        f"{target_url}, but {target_url} does not link back "
                        f"to {source_url}.",
                    )
                )
    return issues


def validate_self_reference(
    hreflang_map: dict[str, dict[str, str]],
) -> list[dict[str, str]]:
    """Validate that every URL includes a self-referencing annotation."""
    return [
        issue(
            "error",
            "missing_self_reference",
            f"{source_url} does not include a self-referencing hreflang "
            "annotation.",
        )
        for source_url, alternates in hreflang_map.items()
        if not any(href == source_url for href in alternates.values())
    ]


def check_code(code: str) -> tuple[str, str, str] | None:
    """Return (severity, rule, explanation) for a bad hreflang code, or
    None when the code is valid."""
    match = HREFLANG_PATTERN.match(code)
    if not match:
        return (
            "error",
            "invalid_code_format",
            (
                "does not match the expected format (x-default, or "
                "language[-script][-region], e.g. en, en-us, zh-hant, es-419)"
            ),
        )
    if code == "x-default":
        return None
    lang, region = match["lang"], match["region"]
    if lang not in ISO_639_1:
        hint = LANGUAGE_HINTS.get(lang)
        return (
            "error",
            "unknown_language_code",
            f"'{lang}' is not an ISO 639-1 language code"
            + (f". Probably meant {hint}" if hint else ""),
        )
    if region and not region.isdigit() and region not in ISO_3166_1:
        hint = REGION_HINTS.get(region)
        return (
            "error",
            "unknown_region_code",
            f"'{region}' is not an ISO 3166-1 Alpha-2 region code"
            + (f". Probably meant {hint}" if hint else ""),
        )
    if lang in SUSPICIOUS_LANGUAGES:
        return ("warning", "likely_wrong_language_code", SUSPICIOUS_LANGUAGES[lang])
    return None


def validate_language_codes(
    hreflang_map: dict[str, dict[str, str]],
) -> list[dict[str, str]]:
    """Validate hreflang language, script, and region codes."""
    issues: list[dict[str, str]] = []
    for source_url, alternates in hreflang_map.items():
        for code in alternates:
            problem = check_code(code)
            if problem:
                severity, rule, why = problem
                issues.append(
                    issue(severity, rule, f"{source_url} uses hreflang='{code}': {why}.")
                )
    return issues


def _build_clusters(
    hreflang_map: dict[str, dict[str, str]],
) -> list[set[str]]:
    """Group URLs into connected components via Union-Find.

    Two URLs are in the same cluster if either declares the other, or
    if a transitive chain of declarations connects them.
    """
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        while parent[x] != x:
            parent[x] = parent[parent[x]]  # path compression
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    for url, alternates in hreflang_map.items():
        parent.setdefault(url, url)
        for href in alternates.values():
            parent.setdefault(href, href)
            union(url, href)

    components: dict[str, set[str]] = defaultdict(set)
    for node in parent:
        components[find(node)].add(node)
    return list(components.values())


def validate_x_default(
    hreflang_map: dict[str, dict[str, str]],
    require: bool = False,
) -> list[dict[str, str]]:
    """Validate x-default presence in each cluster."""
    issues: list[dict[str, str]] = []
    severity = "error" if require else "warning"
    for cluster in _build_clusters(hreflang_map):
        has_x_default = any(
            "x-default" in hreflang_map.get(url, {}) for url in cluster
        )
        if not has_x_default and len(cluster) > 1:
            issues.append(
                issue(
                    severity,
                    "missing_x_default",
                    f"Cluster of {len(cluster)} URLs (e.g. {min(cluster)}) "
                    "has no x-default declaration. x-default is recommended "
                    "for users whose locale matches no declared variant.",
                )
            )
    return issues


def _head(url: str) -> requests.Response:
    response = requests.head(
        url,
        timeout=REQUEST_TIMEOUT_SECONDS,
        allow_redirects=False,
        headers={"User-Agent": USER_AGENT},
    )
    # Some origins and CDNs reject HEAD (405) or do not implement it
    # (501). Retry those with a streamed GET so a HEAD-averse server
    # does not masquerade as a broken hreflang URL. The body is never
    # read; the connection is closed immediately.
    if response.status_code in (405, 501):
        response = requests.get(
            url,
            timeout=REQUEST_TIMEOUT_SECONDS,
            allow_redirects=False,
            stream=True,
            headers={"User-Agent": USER_AGENT},
        )
        response.close()
    return response


def validate_live_urls(
    hreflang_map: dict[str, dict[str, str]],
) -> list[dict[str, str]]:
    """Fetch each declared URL and verify a 200 status without redirect."""
    issues: list[dict[str, str]] = []
    language_urls: set[str] = set()
    x_default_urls: set[str] = set()
    for alternates in hreflang_map.values():
        for code, href in alternates.items():
            (x_default_urls if code == "x-default" else language_urls).add(href)
    all_urls = sorted(language_urls | x_default_urls)

    print(f"Fetching {len(all_urls)} URLs for live verification...", file=sys.stderr)

    def probe(url: str) -> requests.Response | Exception:
        try:
            return _head(url)
        except requests.RequestException as exc:
            return exc

    with ThreadPoolExecutor(max_workers=LIVE_CHECK_WORKERS) as pool:
        results = list(pool.map(probe, all_urls))

    for url, response in zip(all_urls, results, strict=True):
        if isinstance(response, Exception):
            issues.append(
                issue("unverified", "url_fetch_failed", f"Failed to fetch {url}, {response}")
            )
            continue
        status = response.status_code
        if 300 <= status < 400:
            location = response.headers.get("Location", "(unknown)")
            if url not in language_urls:
                issues.append(
                    issue(
                        "warning",
                        "x_default_redirects",
                        f"x-default URL {url} returned {status} redirect to "
                        f"{location}. Fine for an auto-redirecting locale "
                        "selector; otherwise point x-default at a page that "
                        "returns 200.",
                    )
                )
            else:
                issues.append(
                    issue(
                        "error",
                        "url_redirects",
                        f"{url} returned {status} redirect to {location}. "
                        "hreflang URLs must serve content directly without "
                        "redirecting.",
                    )
                )
        elif status != 200:
            issues.append(
                issue(
                    "error",
                    "url_non_200",
                    f"{url} returned HTTP {status}. hreflang URLs must return 200.",
                )
            )
    return issues


def exit_code(issues: list[dict[str, str]]) -> int:
    """1 for any error, else 2 if something could not be verified, else 0."""
    severities = {i["severity"] for i in issues}
    if "error" in severities:
        return 1
    if "unverified" in severities:
        return 2
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--sitemap",
        required=True,
        help="Sitemap URL or local file path. Sitemap indexes are followed.",
    )
    parser.add_argument(
        "--check-urls",
        action="store_true",
        help="Fetch every declared URL and verify 200 status without redirect.",
    )
    parser.add_argument(
        "--require-x-default",
        action="store_true",
        help="Treat missing x-default as an error rather than a warning.",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="Write the JSON report to this path instead of stdout.",
    )
    args = parser.parse_args()

    print(f"Parsing sitemap, {args.sitemap}", file=sys.stderr)
    all_issues: list[dict[str, str]] = []
    try:
        hreflang_map = parse_sitemap(args.sitemap, issues=all_issues)
    except InputError as exc:
        print(f"FATAL: {exc}", file=sys.stderr)
        return 2
    print(
        f"Parsed {len(hreflang_map)} URLs with hreflang annotations.",
        file=sys.stderr,
    )
    if not hreflang_map:
        print("WARN: the sitemap has no hreflang annotations.", file=sys.stderr)

    all_issues.extend(validate_bidirectional(hreflang_map))
    all_issues.extend(validate_self_reference(hreflang_map))
    all_issues.extend(validate_language_codes(hreflang_map))
    all_issues.extend(
        validate_x_default(hreflang_map, require=args.require_x_default)
    )
    if args.check_urls:
        all_issues.extend(validate_live_urls(hreflang_map))

    def count(severity: str) -> int:
        return sum(1 for i in all_issues if i["severity"] == severity)

    report: dict[str, Any] = {
        "sitemap": args.sitemap,
        "urls_with_hreflang": len(hreflang_map),
        "error_count": count("error"),
        "warning_count": count("warning"),
        "unverified_count": count("unverified"),
        "issues": all_issues,
    }

    output_text = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).write_text(output_text, encoding="utf-8")
        print(f"Report written to {args.output}", file=sys.stderr)

    # Console summary
    print(
        f"\nResult, {report['error_count']} errors, {report['warning_count']} "
        f"warnings, {report['unverified_count']} unverified.",
        file=sys.stderr,
    )
    prefixes = {"error": "ERROR", "warning": "WARN ", "unverified": "UNVER"}
    for item in all_issues[:30]:
        print(
            f"  {prefixes[item['severity']]} {item['rule']}, {item['message']}",
            file=sys.stderr,
        )
    if len(all_issues) > 30:
        print(
            f"  ... and {len(all_issues) - 30} more (see JSON report).",
            file=sys.stderr,
        )

    if not args.output:
        print(output_text)

    return exit_code(all_issues)


if __name__ == "__main__":
    sys.exit(main())
