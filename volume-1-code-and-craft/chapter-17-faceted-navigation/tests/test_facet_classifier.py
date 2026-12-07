"""Tests for facet_classifier.py beyond the CI contract suite."""

from __future__ import annotations

import pytest

from facet_classifier import (
    IndexingTier,
    classify_request,
    clear_indexable_combinations,
    get_indexable_combinations,
    register_indexable_combination,
)

BASE = "https://www.example.com/category/shoes"


@pytest.fixture
def curated():
    register_indexable_combination("shoes", {"color": "black"})
    register_indexable_combination("shoes", {"color": "black", "brand": "Nike"})


def test_flat_and_list_values_are_equivalent(curated):
    # dict(request.GET) in Django gives lists; .dict() gives strings.
    for params in ({"color": "black"}, {"color": ["black"]}, {"color": ("Black ",)}):
        c = classify_request("shoes", params)
        assert (c.tier, c.canonical_url) == (IndexingTier.INDEXABLE, f"{BASE}?color=black")


def test_multi_valued_facet_is_its_own_combination(curated):
    assert classify_request("shoes", {"color": ["black", "white"]}).tier == IndexingTier.NOINDEX
    register_indexable_combination("shoes", {"color": ["white", "black"]})
    c = classify_request("shoes", {"color": ["black", "white"]})
    assert c.tier == IndexingTier.INDEXABLE
    assert c.canonical_url == f"{BASE}?color=black&color=white"


def test_canonical_sorts_and_normalizes(curated):
    c = classify_request("shoes", {"brand": "NIKE", "color": "Black"})
    assert c.canonical_url == f"{BASE}?brand=nike&color=black"


@pytest.mark.parametrize("extra", [
    {"utm_source": "x"}, {"sort": "price"}, {"page_size": ""}, {"color2": ""},
])
def test_curated_facet_plus_other_params_is_canonicalized_to_the_facet(curated, extra):
    c = classify_request("shoes", {"color": "black", **extra})
    assert c.tier == IndexingTier.CANONICALIZED
    assert c.canonical_url == f"{BASE}?color=black"
    assert c.meta_robots == "index, follow"


@pytest.mark.parametrize("params", [
    {"color": ""}, {"color": "  "}, {"color": []}, {"utm_source": "x", "sort": "a"},
])
def test_only_empty_tracking_or_transparent_params_canonicalize_to_base(params):
    c = classify_request("shoes", params)
    assert (c.tier, c.canonical_url) == (IndexingTier.CANONICALIZED, BASE)


def test_no_params_is_the_indexable_base():
    c = classify_request("shoes", {})
    assert (c.tier, c.canonical_url) == (IndexingTier.INDEXABLE, BASE)


def test_uncurated_facet_with_tracking_is_noindex(curated):
    c = classify_request("shoes", {"color": "red", "utm_source": "x"})
    assert (c.tier, c.canonical_url, c.meta_robots) == (IndexingTier.NOINDEX, None, "noindex, follow")


def test_extra_parameter_sets_accept_any_iterable():
    c = classify_request("shoes", {"ref": "x", "layout": "grid"},
                         extra_tracking=["ref"], extra_transparent=("layout",))
    assert c.tier == IndexingTier.CANONICALIZED


def test_registration_needs_a_value():
    with pytest.raises(ValueError):
        register_indexable_combination("shoes", {"color": " "})


def test_clear_indexable_combinations(curated):
    register_indexable_combination("boots", {"color": "brown"})
    clear_indexable_combinations("shoes")
    assert get_indexable_combinations("shoes") == set()
    assert get_indexable_combinations("boots")
    clear_indexable_combinations()
    assert get_indexable_combinations("boots") == set()
