#!/usr/bin/env python3
"""
http-response-auditor.py

Audit the HTTP responses of a population of URLs against the
correctness rules Chapter 13 of SEO for Engineers, Volume 1,
establishes as engineering standards.

Checks performed.

  1. Status code correctness, soft 404s, unexpected 404s.
  2. Redirect chain length.
  3. Redirect type correctness, 301 vs 302 for canonical patterns.
  4. Cache header anomalies, no-store on HTML, stale Last-Modified.
  5. Robots directive leakage, noindex in headers or markup.
  6. Mixed content on HTTPS pages.
  7. Conditional request support, 304 on unchanged content.
  8. Canonical signal conflicts, HTML vs HTTP header.
  9. Content-Type correctness.

Usage:
    python http-response-auditor.py --sitemap <url>
    python http-response-auditor.py --urls urls.txt
    python http-response-auditor.py --sitemap <url> --max-redirect-hops 2
    python http-response-auditor.py --sitemap <url> --output report.json

Sitemaps may be gzipped (.xml.gz) or omit the sitemap namespace.

Exit codes:
    0  no errors (warnings allowed)
    1  at least one error
    2  usage error, the sitemap or URL file could not be read or lists
       no URLs, or the only problems are unverified ones (a URL or
       child sitemap that could not be fetched)

Install:
    pip install -r requirements.txt

Reference: SEO for Engineers, Volume 1, Chapter 13.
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
from urllib.parse import urljoin, urlparse

import requests
from lxml import etree, html

REQUEST_TIMEOUT_SECONDS = 30
MAX_REDIRECTS_FOLLOWED = 10
MAX_SITEMAP_INDEX_DEPTH = 3
USER_AGENT = (
    "Mozilla/5.0 (compatible; SeoForEngineersAuditor/1.0; "
    "+https://github.com/nimajafari/seo-for-engineers)"
)

# Phrases that suggest the body is a soft-404 even when status is 200.
SOFT_404_PHRASES = [
    "page not found",
    "page cannot be found",
    "404 not found",
    "the requested url was not found",
    "this page doesn't exist",
    "this page does not exist",
    "sorry, we could not find",
    "the page you are looking for",
    "no results found",
    "out of stock",
    "no products match",
    "this product is no longer available",
]

# Upper bound on body length for the soft-404 heuristic. If a 200
# response is shorter than this and contains one of SOFT_404_PHRASES,
# the URL is flagged for review. Tuned to catch stub error pages
# while accepting small but legitimate content pages.
SOFT_404_BODY_LENGTH_CAP = 8000  # bytes
HTML_NOSTORE_DISABLES_BFCACHE = "no-store"

# Redirect statuses that tell crawlers the move is temporary.
TEMPORARY_REDIRECTS = frozenset({302, 303, 307})

# <link rel> values that load a subresource (and so are mixed content
# over http://). rel=canonical, alternate, next, and so on are only
# references and are not loaded.
SUBRESOURCE_LINK_RELS = frozenset({
    "stylesheet", "icon", "apple-touch-icon", "apple-touch-icon-precomposed",
    "mask-icon", "preload", "modulepreload", "prefetch", "manifest",
})

# Robots directives that keep a page out of the index.
NOINDEX_DIRECTIVES = frozenset({"noindex", "none"})
# Robots meta names / X-Robots-Tag user agents that Google obeys.
GOOGLE_ROBOTS_AGENTS = frozenset({"robots", "googlebot", ""})
# X-Robots-Tag directives that carry their own "name: value".
VALUED_ROBOTS_DIRECTIVES = frozenset({
    "unavailable_after", "max-snippet", "max-image-preview", "max-video-preview",
})


def issue(severity: str, rule: str, message: str) -> dict[str, str]:
    return {"severity": severity, "rule": rule, "message": message}


def _strip_www_prefix(host: str) -> str:
    """Strip a leading 'www.' label only; never an embedded one."""
    return host.removeprefix("www.")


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
    index is still read.
    """
    if errors is None:
        errors = []
    if _seen is None:
        _seen = set()
    _seen.add(source)
    # Hardened parser: no external entity resolution and no network
    # entity loading, so a hostile sitemap cannot trigger XXE or
    # SSRF via DOCTYPE/ENTITY declarations. Matches chapter 14's
    # sitemap-auditor.
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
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


def follow_redirects_manually(
    url: str, max_hops: int = MAX_REDIRECTS_FOLLOWED
) -> tuple[list[dict[str, Any]], requests.Response | None]:
    """
    Walk redirects manually, recording each hop. Returns
    (chain, final_response). final_response is None when the walk did
    not end in a response; the last chain entry then says why:
    "error" (the fetch failed), "loop", "too_many_redirects", or
    "missing_location".

    Uses GET (not HEAD) at every hop so the terminal response
    carries the body needed by downstream checks (canonical
    extraction, mixed-content scan, robots-meta lookup). Issuing
    HEAD then GET would double the request count per URL audited.
    """
    chain: list[dict[str, Any]] = []
    current_url = url
    seen: set[str] = set()

    for _ in range(max_hops + 1):
        seen.add(current_url)
        try:
            response = requests.get(
                current_url,
                timeout=REQUEST_TIMEOUT_SECONDS,
                allow_redirects=False,
                headers={"User-Agent": USER_AGENT},
            )
        except requests.RequestException as exc:
            chain.append({"url": current_url, "error": str(exc)})
            return chain, None

        location = response.headers.get("Location")
        hop: dict[str, Any] = {
            "url": current_url,
            "status": response.status_code,
            "location": urljoin(current_url, location) if location else None,
        }
        chain.append(hop)

        # Not a redirect: this is the terminal response, return it
        # directly so downstream checks can read its body.
        if not 300 <= response.status_code < 400:
            return chain, response

        # Redirect status with no Location header is malformed.
        if not location:
            hop["missing_location"] = True
            return chain, None
        current_url = hop["location"]
        if current_url in seen:
            hop["loop"] = True
            return chain, None

    chain[-1]["too_many_redirects"] = True
    return chain, None


def redirect_hops(chain: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The hops that answered with a 3xx (not the final response)."""
    return [h for h in chain if 300 <= h.get("status", 0) < 400]


def check_redirect_chain(
    chain: list[dict[str, Any]], max_hops: int
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    hops = redirect_hops(chain)
    if len(hops) > max_hops:
        issues.append(issue(
            "error",
            "redirect_chain_too_long",
            f"Redirect chain has {len(hops)} hops, exceeds threshold of "
            f"{max_hops}. Chain: " + " -> ".join(h["url"] for h in chain),
        ))
    return issues


def check_redirect_types(
    chain: list[dict[str, Any]]
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    for i, hop in enumerate(chain):
        status = hop.get("status")
        next_url = hop.get("location")
        current_url = hop.get("url")
        if status not in TEMPORARY_REDIRECTS or not next_url or not current_url:
            continue

        # Detect canonical-pattern redirects that should be 301.
        try:
            current_parsed = urlparse(current_url)
            next_parsed = urlparse(next_url)
        except Exception:
            continue

        # HTTP to HTTPS
        if current_parsed.scheme == "http" and next_parsed.scheme == "https":
            issues.append({
                "severity": "error",
                "rule": "wrong_redirect_type_http_to_https",
                "message": (
                    f"{status} redirect from HTTP to HTTPS at hop {i}, "
                    "should be 301 for permanent protocol upgrade."
                ),
            })
        # www to non-www or non-www to www. Compare with prefix-only
        # stripping so an embedded "www." inside a host (e.g.,
        # "mail.www.example.com") is not silently elided.
        current_host = current_parsed.netloc.lower()
        next_host = next_parsed.netloc.lower()
        current_has_www = current_host.startswith("www.")
        next_has_www = next_host.startswith("www.")
        if current_has_www != next_has_www:
            if (
                _strip_www_prefix(current_host)
                == _strip_www_prefix(next_host)
            ):
                issues.append({
                    "severity": "error",
                    "rule": "wrong_redirect_type_www_normalization",
                    "message": (
                        f"{status} redirect for www normalization at hop {i}, "
                        "should be 301."
                    ),
                })
        # Trailing slash normalization
        if (
            current_parsed.path.rstrip("/") == next_parsed.path.rstrip("/")
            and current_parsed.path != next_parsed.path
        ):
            issues.append({
                "severity": "error",
                "rule": "wrong_redirect_type_trailing_slash",
                "message": (
                    f"{status} redirect for trailing slash normalization at hop {i}, "
                    "should be 301."
                ),
            })
    return issues


def check_status(
    url: str,
    response: requests.Response,
    declared_in_sitemap: bool,
    chain: list[dict[str, Any]] | None = None,
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    status = response.status_code
    if declared_in_sitemap and status == 404:
        issues.append(issue(
            "error", "sitemap_url_returns_404",
            f"URL {url} is declared in the sitemap but returns 404.",
        ))
    elif declared_in_sitemap and 400 <= status < 500:
        issues.append(issue(
            "error", "sitemap_url_client_error",
            f"URL {url} is declared in the sitemap but returns HTTP {status}. "
            "A sitemap should list only indexable URLs that return 200.",
        ))
    if declared_in_sitemap and chain and redirect_hops(chain):
        issues.append(issue(
            "warning", "sitemap_url_redirects",
            f"URL {url} is declared in the sitemap but redirects to "
            f"{response.url}. List the final URL instead.",
        ))
    if 500 <= status < 600:
        # A 5xx on a public URL is a server-side failure that
        # blocks indexing entirely for as long as it persists.
        # Worth surfacing even if the URL is not in the sitemap.
        issues.append(issue(
            "error", "server_error",
            f"URL {url} returns HTTP {status}. Crawlers treat sustained "
            "5xx as a signal to slow or stop fetching the host.",
        ))
    return issues


def check_soft_404(
    url: str, response: requests.Response
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    if response.status_code != 200:
        return issues
    body_lower = response.text.lower()
    body_length = len(response.text)
    matched = [p for p in SOFT_404_PHRASES if p in body_lower]
    if matched and body_length < SOFT_404_BODY_LENGTH_CAP:
        issues.append({
            "severity": "warning",
            "rule": "possible_soft_404",
            "message": (
                f"URL {url} returns 200 but body contains "
                f"not-found language: {matched[0]!r}. Possible soft 404. "
                "If this URL has no content, return 404 or 410."
            ),
        })
    return issues


def check_cache_headers(
    url: str, response: requests.Response
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    content_type = response.headers.get("Content-Type", "").lower()
    if "text/html" not in content_type:
        return issues

    cache_control = response.headers.get("Cache-Control", "").lower()
    if HTML_NOSTORE_DISABLES_BFCACHE in cache_control:
        issues.append({
            "severity": "warning",
            "rule": "no_store_on_html_disables_bfcache",
            "message": (
                f"URL {url} sets Cache-Control: no-store on HTML, "
                "which disables bfcache and degrades INP on "
                "back-navigations."
            ),
        })

    # Check max-age on HTML (long values are usually a mistake).
    if cache_control:
        max_age_match = re.search(r"max-age=(\d+)", cache_control)
        if max_age_match:
            seconds = int(max_age_match.group(1))
            if seconds > 86400 * 7:  # 1 week
                issues.append({
                    "severity": "warning",
                    "rule": "long_max_age_on_html",
                    "message": (
                        f"URL {url} sets Cache-Control: max-age={seconds} "
                        "on HTML. Content changes will not reach crawlers "
                        "until the cache expires. Asset-style cache "
                        "headers on dynamic HTML is the typical cause."
                    ),
                })
    return issues


def _parse_html(response: requests.Response) -> Any | None:
    """Parse an HTML body with links resolved against the final URL
    (and any <base href>). None if the body is not parseable."""
    try:
        doc = html.fromstring(response.content, base_url=response.url)
        doc.make_links_absolute(response.url, resolve_base_href=True)
    except (etree.ParserError, ValueError):
        return None
    return doc


def _is_html(response: requests.Response) -> bool:
    return "text/html" in response.headers.get("Content-Type", "").lower()


def x_robots_noindex(header_value: str) -> bool:
    """True if an X-Robots-Tag value keeps the page out of Google's
    index: noindex or none, either unscoped or for googlebot. A
    directive scoped to another crawler ("bingbot: noindex") does
    not count."""
    agent = ""
    for token in header_value.lower().split(","):
        token = token.strip()
        name, sep, rest = token.partition(":")
        if sep and name.strip() not in VALUED_ROBOTS_DIRECTIVES:
            agent, token = name.strip(), rest.strip()
        if token in NOINDEX_DIRECTIVES and agent in GOOGLE_ROBOTS_AGENTS:
            return True
    return False


def check_robots_directives(
    url: str, response: requests.Response
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    if response.status_code != 200:
        return issues

    # X-Robots-Tag header (requests joins repeated headers with ", ").
    xrobots = response.headers.get("X-Robots-Tag", "")
    if x_robots_noindex(xrobots):
        issues.append(issue(
            "error", "noindex_in_response_header",
            f"URL {url} has X-Robots-Tag: {xrobots}. If this URL is "
            "intended to be indexed, this is the staging-to-production "
            "leakage failure mode.",
        ))

    # <meta name="robots|googlebot" content="..."> in HTML, any case.
    if _is_html(response):
        doc = _parse_html(response)
        for meta in doc.iter("meta") if doc is not None else ():
            name = (meta.get("name") or "").strip().lower()
            content = meta.get("content") or ""
            tokens = {t.strip() for t in content.lower().split(",")}
            if name in GOOGLE_ROBOTS_AGENTS - {""} and tokens & NOINDEX_DIRECTIVES:
                issues.append(issue(
                    "error", "noindex_in_meta_tag",
                    f'URL {url} has <meta name="{meta.get("name")}" '
                    f'content="{content}">. If intended to be indexed, '
                    "this is a deployment regression.",
                ))
    return issues


def _rel_tokens(element: Any) -> set[str]:
    return set((element.get("rel") or "").lower().split())


def _is_http(value: str | None) -> bool:
    return bool(value) and value.strip().lower().startswith("http://")


def check_mixed_content(
    url: str, response: requests.Response
) -> list[dict[str, str]]:
    """Subresources loaded over http:// from a page served over
    https:// (judged by the final URL, after redirects)."""
    issues: list[dict[str, str]] = []
    if not response.url.lower().startswith("https://") or not _is_html(response):
        return issues
    doc = _parse_html(response)
    if doc is None:
        return issues

    http_refs: list[str] = []
    for el in doc.iter("img", "script", "iframe", "audio", "video", "source", "track", "embed", "input"):
        if _is_http(el.get("src")):
            http_refs.append(el.get("src"))
        for candidate in (el.get("srcset") or "").split(","):
            ref = candidate.strip().split(" ")[0]
            if _is_http(ref):
                http_refs.append(ref)
    for el in doc.iter("object"):
        if _is_http(el.get("data")):
            http_refs.append(el.get("data"))
    for el in doc.iter("link"):
        if _rel_tokens(el) & SUBRESOURCE_LINK_RELS and _is_http(el.get("href")):
            http_refs.append(el.get("href"))
    if http_refs:
        issues.append(issue(
            "error", "mixed_content_on_https",
            f"URL {url} (HTTPS) loads {len(http_refs)} subresource(s) over "
            f"plain HTTP. Browsers block or warn on these. Example: {http_refs[0]}",
        ))

    insecure_forms = [f.get("action") for f in doc.iter("form") if _is_http(f.get("action"))]
    if insecure_forms:
        issues.append(issue(
            "warning", "insecure_form_action",
            f"URL {url} (HTTPS) submits a form to plain HTTP: {insecure_forms[0]}",
        ))
    return issues


def check_canonical_conflict(
    url: str, response: requests.Response
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    if not _is_html(response):
        return issues
    base = response.url or url

    # Canonical from the Link header. requests splits the header into
    # links keyed by rel, which copes with commas inside URLs.
    header_canonical = None
    for link in requests.utils.parse_header_links(response.headers.get("Link", "")):
        if "canonical" in link.get("rel", "").lower().split() and link.get("url"):
            header_canonical = urljoin(base, link["url"])
            break

    # Canonicals from the HTML, resolved against the final URL and
    # any <base href>.
    doc = _parse_html(response)
    html_canonicals: list[str] = []
    for el in doc.iter("link") if doc is not None else ():
        href = (el.get("href") or "").strip()
        if "canonical" in _rel_tokens(el) and href and href not in html_canonicals:
            html_canonicals.append(href)

    if len(html_canonicals) > 1:
        issues.append(issue(
            "error", "multiple_canonicals",
            f"URL {url} declares {len(html_canonicals)} different "
            f"<link rel=\"canonical\"> URLs: {', '.join(html_canonicals)}. "
            "Search engines may ignore all of them.",
        ))
    if header_canonical and html_canonicals and header_canonical != html_canonicals[0]:
        issues.append(issue(
            "error", "canonical_signal_conflict",
            f"URL {url} has conflicting canonical signals. "
            f"HTTP Link header: {header_canonical}. "
            f"HTML <link rel=\"canonical\">: {html_canonicals[0]}. "
            "Remove one to make the signal unambiguous.",
        ))
    return issues


def check_content_type(
    url: str, response: requests.Response
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    content_type = response.headers.get("Content-Type", "").lower()
    parsed = urlparse(response.url or url)
    path_lower = parsed.path.lower()

    if path_lower.endswith(".xml"):
        if "xml" not in content_type:
            issues.append({
                "severity": "warning",
                "rule": "sitemap_wrong_content_type",
                "message": (
                    f"URL {url} appears to be a sitemap but Content-Type "
                    f"is {content_type!r}. Should be application/xml."
                ),
            })
    elif path_lower.endswith("/robots.txt"):
        if "text/plain" not in content_type:
            issues.append({
                "severity": "warning",
                "rule": "robots_wrong_content_type",
                "message": (
                    f"URL {url} is robots.txt but Content-Type is "
                    f"{content_type!r}. Should be text/plain."
                ),
            })
    elif "text/html" in content_type and "charset" not in content_type:
        issues.append({
            "severity": "warning",
            "rule": "html_missing_charset",
            "message": (
                f"URL {url} returns text/html without a charset "
                "parameter. Should be text/html; charset=utf-8."
            ),
        })
    return issues


def check_conditional_requests(
    url: str, response: requests.Response
) -> list[dict[str, str]]:
    issues: list[dict[str, str]] = []
    if response.status_code != 200:
        return issues

    last_modified = response.headers.get("Last-Modified")
    etag = response.headers.get("ETag")

    if not last_modified and not etag:
        issues.append({
            "severity": "warning",
            "rule": "no_conditional_request_headers",
            "message": (
                f"URL {url} returns no Last-Modified or ETag. "
                "Crawlers cannot use conditional requests, wasting "
                "crawl budget on unchanged content."
            ),
        })
        return issues

    # Send a conditional request and check for 304. Target the final
    # (post-redirect) URL, not the original: the Last-Modified/ETag we
    # are validating belong to the terminal response, and re-requesting
    # a redirecting URL would just return the 3xx, producing a false
    # conditional_request_not_honored finding.
    final_url = response.url or url
    headers = {"User-Agent": USER_AGENT}
    if last_modified:
        headers["If-Modified-Since"] = last_modified
    if etag:
        headers["If-None-Match"] = etag

    try:
        conditional_response = requests.get(
            final_url,
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers=headers,
            allow_redirects=False,
        )
    except requests.RequestException:
        return issues

    if conditional_response.status_code != 304:
        issues.append({
            "severity": "warning",
            "rule": "conditional_request_not_honored",
            "message": (
                f"URL {url} returns {conditional_response.status_code} "
                f"for a conditional request, expected 304. "
                "Last-Modified or ETag may advance on every request, "
                "negating crawl efficiency benefits."
            ),
        })
    return issues


def audit_url(
    url: str,
    declared_in_sitemap: bool,
    max_redirect_hops: int,
    skip_conditional: bool,
) -> list[dict[str, Any]]:
    chain, final_response = follow_redirects_manually(url)

    issues: list[dict[str, Any]] = []
    issues.extend(check_redirect_chain(chain, max_redirect_hops))
    issues.extend(check_redirect_types(chain))

    if final_response is None:
        last = chain[-1]
        if "error" in last:
            issues.append(issue(
                "unverified", "fetch_failed",
                f"URL {last['url']} could not be fetched: {last['error']}",
            ))
        elif last.get("loop"):
            issues.append(issue(
                "error", "redirect_loop",
                "Redirect loop: " + " -> ".join(h["url"] for h in chain)
                + f" -> {last['location']}",
            ))
        elif last.get("missing_location"):
            issues.append(issue(
                "error", "redirect_without_location",
                f"URL {last['url']} returned HTTP {last['status']} with no "
                "Location header.",
            ))
        else:
            issues.append(issue(
                "error", "too_many_redirects",
                f"URL {url} still redirected after {len(chain)} hops.",
            ))
        for item in issues:
            item["url"] = url
        return issues

    issues.extend(check_status(url, final_response, declared_in_sitemap, chain))
    issues.extend(check_soft_404(url, final_response))
    issues.extend(check_cache_headers(url, final_response))
    issues.extend(check_robots_directives(url, final_response))
    issues.extend(check_mixed_content(url, final_response))
    issues.extend(check_canonical_conflict(url, final_response))
    issues.extend(check_content_type(url, final_response))
    if not skip_conditional:
        issues.extend(check_conditional_requests(url, final_response))

    for item in issues:
        item["url"] = url
    return issues


def non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError(f"must be 0 or more, got {value}")
    return number


def positive_int(value: str) -> int:
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {value}")
    return number


def exit_code(issues: list[dict[str, Any]], load_errors: list[str]) -> int:
    """1 for any error, else 2 if something could not be checked, else 0."""
    severities = {i["severity"] for i in issues}
    if "error" in severities:
        return 1
    if "unverified" in severities or load_errors:
        return 2
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument(
        "--sitemap",
        help="Sitemap URL or local file path.",
    )
    source.add_argument(
        "--urls",
        help="Path to a file with one URL per line.",
    )
    parser.add_argument(
        "--max-redirect-hops",
        type=non_negative_int,
        default=1,
        help="Allowed number of redirect hops. Default 1 (single hop).",
    )
    parser.add_argument(
        "--skip-conditional",
        action="store_true",
        help="Skip conditional-request verification (faster).",
    )
    parser.add_argument(
        "--limit",
        type=positive_int,
        default=None,
        help="Limit the audit to the first N URLs.",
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
    if not urls:
        print("FATAL: no URLs to audit.", file=sys.stderr)
        return 2
    declared_in_sitemap = args.sitemap is not None
    if args.limit:
        urls = urls[: args.limit]
    print(f"Auditing {len(urls)} URLs.", file=sys.stderr)

    all_issues: list[dict[str, Any]] = []
    for i, url in enumerate(urls, 1):
        if i % 25 == 0:
            print(f"  ... {i}/{len(urls)}", file=sys.stderr)
        try:
            all_issues.extend(audit_url(
                url,
                declared_in_sitemap=declared_in_sitemap,
                max_redirect_hops=args.max_redirect_hops,
                skip_conditional=args.skip_conditional,
            ))
        # One bad URL must not stop the audit.
        except Exception as exc:  # noqa: BLE001
            all_issues.append({
                "severity": "unverified",
                "rule": "audit_exception",
                "url": url,
                "message": f"Audit raised exception, {exc!r}",
            })

    def count(severity: str) -> int:
        return sum(1 for i in all_issues if i["severity"] == severity)

    rule_counts: dict[str, int] = defaultdict(int)
    for item in all_issues:
        rule_counts[item["rule"]] += 1

    report = {
        "urls_audited": len(urls),
        "error_count": count("error"),
        "warning_count": count("warning"),
        "unverified_count": count("unverified"),
        "unreadable_sitemaps": load_errors,
        "issues_by_rule": dict(rule_counts),
        "issues": all_issues,
    }

    output_text = json.dumps(report, indent=2)
    if args.output:
        Path(args.output).write_text(output_text, encoding="utf-8")
        print(f"Report written to {args.output}", file=sys.stderr)

    print(
        f"\nResult, {report['error_count']} errors, {report['warning_count']} "
        f"warnings, {report['unverified_count']} unverified across "
        f"{len(urls)} URLs.",
        file=sys.stderr,
    )
    print("By rule:", file=sys.stderr)
    for rule, n in sorted(rule_counts.items(), key=lambda x: -x[1]):
        print(f"  {rule}, {n}", file=sys.stderr)

    if not args.output:
        print(output_text)

    return exit_code(all_issues, load_errors)


if __name__ == "__main__":
    sys.exit(main())