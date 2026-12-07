"""
facet_classifier.py

Reference implementation of the centralized tier classification
function from Chapter 17 of SEO for Engineers, Volume 1.

A category page request maps to one of three tiers. The function is
the single point of decision for how every faceted URL on the site
should be treated by Google.

  Tier 1 (INDEXABLE):    self-canonical, index, follow, in sitemap
  Tier 2 (CANONICALIZED): canonical to the base page (or to the curated
                          facet URL when only tracking or presentation
                          parameters were added to it), index, follow
  Tier 3 (NOINDEX):       no canonical or self-canonical, noindex, follow

Tier 4 (robots.txt-blocked) URLs do not reach this function.
Tier 5 (pure client state) never produces a URL change.

The facet registry is in-memory for testability. In production it
should be backed by a config store or database that the sitemap
generator also reads.

Query parameters may be passed as a flat dict of strings or with a
list of values per name, so both `request.GET.dict()` and
`dict(request.GET.lists())` (Django) or `dict(request.args.lists())`
(Flask) work. Empty values are ignored, as normalize_query.py drops
them.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import Enum
from urllib.parse import urlencode

BASE_HOST = "https://www.example.com"


class IndexingTier(Enum):
    INDEXABLE = 1
    CANONICALIZED = 2
    NOINDEX = 3
    BLOCKED = 4  # handled by robots.txt; included for completeness


@dataclass(frozen=True)
class Classification:
    tier: IndexingTier
    canonical_url: str | None
    meta_robots: str


# Parameters that are tracking-only. They never affect content and
# their canonical is always the URL without them.
DEFAULT_TRACKING_PARAMS = frozenset({
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "gclid", "gbraid", "wbraid", "dclid",
    "fbclid",
    "msclkid",
    "mc_cid", "mc_eid",
    "sessionid", "sid", "PHPSESSID", "jsessionid",
    "_ga", "_gl",
})

# Parameters that change presentation but not the set of indexable
# results. Their canonical is the base category page.
DEFAULT_TRANSPARENT_PARAMS = frozenset({
    "sort", "order",
    "per_page", "page_size", "items_per_page",
    "view", "display",
})


# In-memory facet registry. Maps category slug to a set of frozensets
# of (param_name, param_value) tuples that have been promoted to
# Tier 1.
_INDEXABLE_COMBINATIONS: dict[str, set[frozenset]] = {}


def _facet_pairs(params: dict) -> frozenset:
    """(name, normalized value) pairs, one per non-empty value. A value
    may be a string or an iterable of strings (a multi-valued
    parameter)."""
    pairs = set()
    for key, value in params.items():
        values = [value] if isinstance(value, str) else list(value)
        for v in values:
            normalized = _normalize_facet_value(v)
            if normalized:
                pairs.add((key, normalized))
    return frozenset(pairs)


def register_indexable_combination(category_slug: str, facets: dict) -> None:
    """Add a facet combination to the curated indexable set.

    Facet values are normalized at registration time using the same
    rules classify_request applies at lookup time (lowercased and
    stripped), so case-variant registrations resolve symmetrically.

    Example:
        register_indexable_combination("shoes", {"color": "black"})
        register_indexable_combination("shoes", {"brand": "nike"})
    """
    signature = _facet_pairs(facets)
    if not signature:
        raise ValueError("an indexable combination needs at least one facet value")
    _INDEXABLE_COMBINATIONS.setdefault(category_slug, set()).add(signature)


def clear_indexable_combinations(category_slug: str | None = None) -> None:
    """Remove the curated combinations for one category, or all of them."""
    if category_slug is None:
        _INDEXABLE_COMBINATIONS.clear()
    else:
        _INDEXABLE_COMBINATIONS.pop(category_slug, None)


def get_indexable_combinations(category_slug: str) -> set[frozenset]:
    return _INDEXABLE_COMBINATIONS.get(category_slug, set())


def is_tracking_parameter(name: str,
                          extra: Iterable[str] | None = None) -> bool:
    return name in DEFAULT_TRACKING_PARAMS or (extra is not None and name in extra)


def is_transparent_parameter(name: str,
                             extra: Iterable[str] | None = None) -> bool:
    return name in DEFAULT_TRANSPARENT_PARAMS or (extra is not None and name in extra)


def _normalize_facet_value(value: str) -> str:
    """Lowercase and strip a facet value for canonical comparison."""
    return value.lower().strip()


def classify_request(
    category_slug: str,
    query_params: dict,
    extra_tracking: Iterable[str] | None = None,
    extra_transparent: Iterable[str] | None = None,
) -> Classification:
    """Classify a request into an indexing tier.

    Args:
        category_slug: The category path segment, without leading slash.
        query_params: Query parameter name to value, or to a list of
            values for a multi-valued parameter.
        extra_tracking: Optional additional tracking parameter names.
        extra_transparent: Optional additional transparent parameter names.

    Returns:
        Classification with tier, canonical URL (where applicable),
        and meta-robots directive.
    """
    base_url = f"{BASE_HOST}/category/{category_slug}"
    extra_tracking = set(extra_tracking or ())
    extra_transparent = set(extra_transparent or ())

    # Parameters whose values are all empty are ignored.
    present = {k: v for k, v in query_params.items() if _facet_pairs({k: v})}
    tracking = {k for k in present if is_tracking_parameter(k, extra_tracking)}
    transparent = {
        k for k in present
        if k not in tracking and is_transparent_parameter(k, extra_transparent)
    }
    facet_params = {
        k: v for k, v in present.items() if k not in tracking and k not in transparent
    }

    # Q1/Q2: only tracking, transparent or empty parameters? The URL is
    # a duplicate of the base page.
    # Q3: no parameters at all? Base category, indexable.
    if not facet_params:
        return Classification(
            tier=IndexingTier.CANONICALIZED if query_params else IndexingTier.INDEXABLE,
            canonical_url=base_url,
            meta_robots="index, follow",
        )

    # Q4: Facet parameters present. Check the curated indexable set.
    facet_signature = _facet_pairs(facet_params)

    if facet_signature in get_indexable_combinations(category_slug):
        canonical = f"{base_url}?{urlencode(sorted(facet_signature))}"
        # With anything else in the query (tracking, presentation or empty
        # parameters), the URL is a duplicate of the curated facet page.
        tier = (
            IndexingTier.CANONICALIZED if set(query_params) - set(facet_params)
            else IndexingTier.INDEXABLE
        )
        return Classification(
            tier=tier,
            canonical_url=canonical,
            meta_robots="index, follow",
        )

    # Default: facet combination is not in the curated set.
    # Tier 3: noindex, no canonical to a different URL.
    return Classification(
        tier=IndexingTier.NOINDEX,
        canonical_url=None,
        meta_robots="noindex, follow",
    )
