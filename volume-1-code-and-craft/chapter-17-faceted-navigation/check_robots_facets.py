#!/usr/bin/env python3
"""
check_robots_facets.py

Faceted-navigation-specific robots.txt CI check from Chapter 17.

Asserts that a list of business-critical category and product URLs
remain crawlable by Googlebot, and that a list of tracking-only and
session-only URL patterns remain blocked. This is the minimum
defensive check for any deploy that touches robots.txt on a site
with faceted navigation.

Rules are evaluated with Google's semantics (google_robots.py):
wildcards, longest match, exact user-agent tokens. Python's
urllib.robotparser gives different answers for typical facet rules
such as `Disallow: /*?*sessionid=`.

For broader robots.txt validation including catch-all-Disallow
detection, asset-path blocking, and assertion-suite formats, see
the Chapter 15 tooling at
volume-1-code-and-craft/chapter-15-robots-txt/robots-ci-check.py.

Usage:
    python check_robots_facets.py https://www.example.com/robots.txt
    python check_robots_facets.py public/robots.txt

Exit codes: 0 all assertions pass, 1 an assertion failed, 2 usage
error or robots.txt could not be read (a 5xx, 429 or network error;
a 4xx means no rules, as it does for Google).
"""

import sys

from google_robots import RobotsTxt, RobotsUnavailable, load_robots

USER_AGENT = "Googlebot"

# URLs that MUST remain crawlable for indexing to work.
# Extend this list with every Tier 1 URL pattern in your site.
CRITICAL_URLS = [
    "https://www.example.com/",
    "https://www.example.com/category/shoes",
    "https://www.example.com/category/shoes/running",
    "https://www.example.com/product/nike-pegasus-41",
    "https://www.example.com/size-10-running-shoes",
    # Curated Tier 1 facet promotions, if you use path-based facets
    "https://www.example.com/category/shoes/black",
    "https://www.example.com/category/shoes/red",
    # Critical static assets needed for rendering
    "https://www.example.com/static/app.css",
    "https://www.example.com/static/app.js",
]

# URLs that MUST remain blocked. These are the Tier 4 patterns
# from the chapter: session, tracking, and infinite-combination
# parameters that have zero indexing value and zero link equity.
BLOCKED_URLS = [
    "https://www.example.com/category/shoes?sessionid=abc123",
    "https://www.example.com/category/shoes?sid=xyz",
    "https://www.example.com/category/shoes?utm_source=facebook",
    "https://www.example.com/category/shoes?utm_campaign=spring",
    "https://www.example.com/category/shoes?gclid=Cj0KCQ",
    "https://www.example.com/category/shoes?fbclid=IwAR",
    "https://www.example.com/category/shoes?price_min=43&price_max=179",
    "https://www.example.com/search?q=running+shoes",
]


def failures(robots: RobotsTxt, critical=CRITICAL_URLS, blocked=BLOCKED_URLS) -> list[str]:
    """Return one message per failed assertion."""
    messages = [
        f"{url} is blocked but should be crawlable"
        for url in critical if not robots.can_fetch(USER_AGENT, url)
    ]
    messages += [
        f"{url} is crawlable but should be blocked"
        for url in blocked if robots.can_fetch(USER_AGENT, url)
    ]
    return messages


def check_robots(source: str) -> bool:
    """Load robots.txt from a URL or file and print the result.
    Raises RobotsUnavailable if it cannot be read."""
    found = failures(load_robots(source))
    for message in found:
        print(f"FAIL: {message}")
    if not found:
        print(f"OK: {len(CRITICAL_URLS)} crawlable, "
              f"{len(BLOCKED_URLS)} blocked, all assertions passed")
    return not found


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: check_robots_facets.py <robots.txt URL or file>", file=sys.stderr)
        return 2
    try:
        return 0 if check_robots(argv[0]) else 1
    except RobotsUnavailable as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
