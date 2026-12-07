"""
test_facet_head_tags.py

CI assertion suite for faceted navigation head tags. Runs in two
modes:

  1. Local (default): asserts against the in-memory classifier in
     facet_classifier.py.
  2. HTTP: asserts against a live origin. Pass --base-url and
     optionally --robots-url to enable.

Both modes test the same architectural contract:

  - Tier 1 URLs: 200, index/follow, self-canonical.
  - Tier 2 URLs: 200, index/follow, canonical to base (or a 301/308
    to it).
  - Tier 3 URLs: 200, noindex/follow, self-canonical or no canonical.
  - Tier 4 URLs: disallowed in robots.txt (Google's semantics).
  - Empty-result facets: 404 (not 200 with empty results).
"""

from __future__ import annotations

import re
from urllib.parse import urljoin

import pytest

from facet_classifier import (
    IndexingTier,
    classify_request,
    clear_indexable_combinations,
    register_indexable_combination,
)
from google_robots import RobotsUnavailable, load_robots

# --- Test fixtures: the facet registry under test ----------------

def setup_module(module):
    """Register the curated Tier 1 combinations for the test catalog."""
    clear_indexable_combinations("shoes")
    register_indexable_combination("shoes", {"color": "black"})
    register_indexable_combination("shoes", {"color": "white"})
    register_indexable_combination("shoes", {"brand": "nike"})
    register_indexable_combination("shoes", {"category": "running"})


def teardown_module(module):
    clear_indexable_combinations("shoes")


# --- Local-mode tests (classifier semantics) --------------------
# CLI options (--base-url, --robots-url) and the matching session
# fixtures live in conftest.py, which is where pytest expects them.

class TestClassifierLocal:
    """Assert the classifier's output for each tier."""

    def test_base_category_is_indexable(self):
        c = classify_request("shoes", {})
        assert c.tier == IndexingTier.INDEXABLE
        assert c.meta_robots == "index, follow"
        assert c.canonical_url and c.canonical_url.endswith("/category/shoes")

    def test_curated_facet_is_indexable(self):
        c = classify_request("shoes", {"color": "black"})
        assert c.tier == IndexingTier.INDEXABLE
        assert c.meta_robots == "index, follow"
        assert c.canonical_url is not None
        assert "color=black" in c.canonical_url

    def test_uncurated_facet_is_noindex(self):
        c = classify_request("shoes", {"color": "neon-green"})
        assert c.tier == IndexingTier.NOINDEX
        assert c.meta_robots == "noindex, follow"
        assert c.canonical_url is None  # no cross-canonical on noindex

    def test_multi_facet_outside_registry_is_noindex(self):
        c = classify_request("shoes", {"color": "black", "size": "10"})
        assert c.tier == IndexingTier.NOINDEX
        assert c.meta_robots == "noindex, follow"
        assert c.canonical_url is None

    def test_tracking_only_canonicalizes_to_base(self):
        c = classify_request("shoes", {"utm_source": "newsletter"})
        assert c.tier == IndexingTier.CANONICALIZED
        assert c.meta_robots == "index, follow"
        assert c.canonical_url.endswith("/category/shoes")

    def test_transparent_only_canonicalizes_to_base(self):
        c = classify_request("shoes", {"sort": "price_asc"})
        assert c.tier == IndexingTier.CANONICALIZED
        assert c.meta_robots == "index, follow"
        assert c.canonical_url.endswith("/category/shoes")

    def test_session_parameter_canonicalizes_to_base(self):
        c = classify_request("shoes", {"sessionid": "abc123"})
        assert c.tier == IndexingTier.CANONICALIZED
        assert c.canonical_url.endswith("/category/shoes")

    def test_facet_value_is_case_insensitive(self):
        c1 = classify_request("shoes", {"color": "black"})
        c2 = classify_request("shoes", {"color": "BLACK"})
        c3 = classify_request("shoes", {"color": "Black"})
        assert c1.tier == c2.tier == c3.tier == IndexingTier.INDEXABLE

    def test_registration_normalizes_value_case(self):
        """
        Regression: registering a value with non-lowercase casing
        (e.g. "Red") must still match a lowercase lookup. Before the
        fix, registration stored the raw value and the lookup
        normalized only the input, so case-mismatched pairs silently
        fell through to NOINDEX.
        """
        register_indexable_combination("shoes", {"color": "Red"})
        assert classify_request(
            "shoes", {"color": "red"}
        ).tier == IndexingTier.INDEXABLE
        assert classify_request(
            "shoes", {"color": "RED"}
        ).tier == IndexingTier.INDEXABLE

    def test_curated_facet_with_sort_canonicalizes_to_facet(self):
        c = classify_request("shoes", {"color": "black", "sort": "price_asc"})
        assert c.tier == IndexingTier.CANONICALIZED
        assert c.meta_robots == "index, follow"
        assert c.canonical_url.endswith("/category/shoes?color=black")

    def test_multi_valued_query_params_are_accepted(self):
        # dict(request.GET.lists()) in Django, dict(request.args.lists()) in Flask.
        c = classify_request("shoes", {"color": ["black"], "utm_source": ["x"]})
        assert c.tier == IndexingTier.CANONICALIZED
        assert c.canonical_url.endswith("/category/shoes?color=black")


# --- HTTP-mode tests (live origin) ------------------------------

@pytest.fixture
def http_client(base_url):
    if base_url is None:
        pytest.skip("--base-url not provided; skipping HTTP-mode tests")
    import requests
    session = requests.Session()
    session.headers.update({
        "User-Agent": "FacetHeadTagTester/2.0 (+chapter-17-tooling)",
    })
    return session


# Directives that carry a value after a colon; anything else before a
# colon in X-Robots-Tag names the crawler the directives are for.
_VALUED_DIRECTIVES = {"max-snippet", "max-image-preview", "max-video-preview", "unavailable_after"}


def _canonical(response) -> str | None:
    """The canonical URL from <link rel=canonical> or a Link header,
    resolved against the response URL (relative canonicals are valid)."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(response.text, "html.parser")
    link = soup.find("link", rel="canonical")
    href = link.get("href") if link else None
    if not href:
        href = response.links.get("canonical", {}).get("url")
    return urljoin(response.url, href.strip()) if href else None


def _robots_directives(response) -> set[str]:
    """Every robots directive that applies to Googlebot, from
    <meta name="robots">, <meta name="googlebot"> and X-Robots-Tag.
    Google applies all of them, so a noindex in any one counts."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(response.text, "html.parser")
    directives = set()
    for meta in soup.find_all("meta", attrs={"name": re.compile(r"^(robots|googlebot)$", re.IGNORECASE)}):
        directives.update(d.strip().lower() for d in meta.get("content", "").split(","))
    # requests joins repeated X-Robots-Tag headers with ", ".
    agent = None
    for raw in response.headers.get("X-Robots-Tag", "").split(","):
        directive = raw.strip().lower()
        name, sep, rest = directive.partition(":")
        if sep and name.strip() not in _VALUED_DIRECTIVES:
            agent, directive = name.strip(), rest.strip()
        if agent in (None, "googlebot"):
            directives.add(directive)
    directives.discard("")
    return directives


def _get(http_client, url):
    return http_client.get(url, allow_redirects=False)


def _same(a: str, b: str) -> bool:
    return a.rstrip("/") == b.rstrip("/")


def _assert_canonicalizes_to(resp, url, expected):
    """Either a permanent redirect to expected, or 200 with a canonical
    to it. Both are acceptable; the chapter argues for either."""
    if resp.status_code in (301, 308):
        location = urljoin(url, resp.headers["Location"])
        assert _same(location.split("?")[0], expected), f"{url} redirects to {location}"
        return
    assert resp.status_code == 200, f"expected 200 or 301/308, got {resp.status_code}"
    assert "noindex" not in _robots_directives(resp)
    canonical = _canonical(resp)
    assert canonical is not None and _same(canonical, expected), \
        f"{url} must canonicalize to {expected}; got {canonical}"


class TestHeadTagsHTTP:
    """Assert the live origin emits the head tags the classifier specifies."""

    def test_base_category_serves_index_and_self_canonical(self, http_client, base_url):
        url = f"{base_url.rstrip('/')}/category/shoes"
        resp = _get(http_client, url)
        assert resp.status_code == 200, f"expected 200, got {resp.status_code}"

        directives = _robots_directives(resp)
        assert "noindex" not in directives, \
            f"base category {url} should be indexable; saw {sorted(directives)}"
        canonical = _canonical(resp)
        assert canonical is not None, "base category must have a canonical tag"
        assert _same(canonical, url), \
            f"base category should have a self-canonical; got {canonical}"

    def test_curated_facet_serves_index_and_self_canonical(self, http_client, base_url):
        url = f"{base_url.rstrip('/')}/category/shoes?color=black"
        resp = _get(http_client, url)
        assert resp.status_code == 200, f"expected 200, got {resp.status_code}"
        assert "noindex" not in _robots_directives(resp)
        canonical = _canonical(resp)
        assert canonical is not None and _same(canonical, url), \
            f"curated facet {url} should have a self-canonical; got {canonical}"

    def test_uncurated_facet_serves_noindex(self, http_client, base_url):
        url = f"{base_url.rstrip('/')}/category/shoes?color=neon-green"
        resp = _get(http_client, url)
        assert resp.status_code == 200

        directives = _robots_directives(resp)
        assert "noindex" in directives, \
            f"uncurated facet {url} must emit noindex; saw {sorted(directives)}"

    def test_noindex_facet_has_no_cross_canonical(self, http_client, base_url):
        url = f"{base_url.rstrip('/')}/category/shoes?color=neon-green"
        canonical = _canonical(_get(http_client, url))
        if canonical:
            assert _same(canonical, url), \
                f"noindex page must use self-canonical or no canonical, " \
                f"never a cross-canonical to a different URL; got {canonical}"

    def test_transparent_parameter_canonicalizes_to_base(self, http_client, base_url):
        url = f"{base_url.rstrip('/')}/category/shoes?sort=price_asc"
        base_category = f"{base_url.rstrip('/')}/category/shoes"
        _assert_canonicalizes_to(_get(http_client, url), url, base_category)

    def test_tracking_url_canonicalizes_to_base(self, http_client, base_url):
        url = f"{base_url.rstrip('/')}/category/shoes?utm_source=newsletter"
        base_category = f"{base_url.rstrip('/')}/category/shoes"
        _assert_canonicalizes_to(_get(http_client, url), url, base_category)


@pytest.fixture
def live_robots(http_client, robots_url):
    if robots_url is None:
        pytest.skip("--robots-url not provided")
    try:
        return load_robots(robots_url)
    except RobotsUnavailable as e:
        pytest.fail(str(e))


class TestRobotsTxt:
    """Assert blocked patterns are actually disallowed in production,
    evaluated with Google's robots.txt semantics."""

    def test_session_pattern_is_blocked(self, live_robots, base_url):
        blocked_url = f"{base_url.rstrip('/')}/category/shoes?sessionid=abc123"
        assert not live_robots.can_fetch("Googlebot", blocked_url), \
            f"session URL {blocked_url} must be disallowed in robots.txt"

    def test_internal_search_is_blocked(self, live_robots, base_url):
        search_url = f"{base_url.rstrip('/')}/search?q=anything"
        assert not live_robots.can_fetch("Googlebot", search_url), \
            f"internal search {search_url} should be disallowed in robots.txt"


class TestEmptyResultFacets:
    """Empty-result facets must 404, not serve 200 with an empty list."""

    def test_impossible_combination_returns_404(self, http_client, base_url):
        # A facet combination that should yield zero products.
        url = f"{base_url.rstrip('/')}/category/shoes?color=neon-green&size=99"
        resp = _get(http_client, url)
        assert resp.status_code == 404, \
            f"empty-result facet {url} must return 404, not {resp.status_code}"
