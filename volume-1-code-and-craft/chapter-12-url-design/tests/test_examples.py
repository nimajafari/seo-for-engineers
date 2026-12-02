"""Tests for the Python reference snippets: the canonical URL
generator, URL normalization, and the Flask article router."""

from __future__ import annotations

import pytest
from conftest import load_script

canon = load_script("canonical-url-generator.example.py", "canonical_url_generator")
norm = load_script("url-normalization.example.py", "url_normalization")
router = load_script("article-router.example.py", "article_router")


# canonical-url-generator.example.py -------------------------------------------------

CONFIG = canon.CanonicalConfig(base_url="https://e.com")


@pytest.mark.parametrize("params, expected", [
    ({}, "https://e.com/products"),
    ({"category": "shoes", "sort": "price", "utm_source": "x"}, "https://e.com/products?category=shoes"),
    ({"category": "", "brand": "acme"}, "https://e.com/products?brand=acme"),
    ({"type": "a", "brand": "b"}, "https://e.com/products?brand=b&type=a"),
])
def test_generate_canonical(params, expected):
    assert canon.generate_canonical("/products", params, CONFIG) == expected


def test_multi_value_order_does_not_change_the_canonical():
    a = canon.generate_canonical("/p", {"category": ["shoes", "boots"]}, CONFIG)
    b = canon.generate_canonical("/p", {"category": ["boots", "shoes", "boots", ""]}, CONFIG)
    assert a == b == "https://e.com/p?category=boots&category=shoes"


def test_base_url_and_path_slashes_are_joined_once():
    config = canon.CanonicalConfig(base_url="https://e.com/")
    assert canon.generate_canonical("/p", {}, config) == "https://e.com/p"
    assert canon.generate_canonical("p", {}, config) == "https://e.com/p"


def test_unknown_parameters_are_logged_and_dropped(caplog):
    caplog.set_level("INFO")
    assert canon.generate_canonical("/p", {"promo": "x"}, CONFIG) == "https://e.com/p"
    assert "'promo'" in caplog.text


# url-normalization.example.py ---------------------------------------------------------

@pytest.mark.parametrize("url, expected", [
    ("https://EXAMPLE.com/Products?color=red&category=shoes#reviews",
     "https://example.com/Products?category=shoes&color=red"),
    ("https://e.com/products/", "https://e.com/products"),
    ("https://e.com/", "https://e.com/"),
    ("https://e.com/blog?tag=z&tag=a", "https://e.com/blog?tag=a&tag=z"),
    ("HTTPS://e.com:443/a", "https://e.com/a"),
    ("http://e.com:80/a", "http://e.com/a"),
    ("http://e.com:8080/a", "http://e.com:8080/a"),
    ("https://e.com:80/a", "https://e.com:80/a"),
    ("http://User:Pass@E.com/a", "http://User:Pass@e.com/a"),
])
def test_normalize_url(url, expected):
    assert norm.normalize_url(url) == expected


def test_strip_insignificant_params():
    url = "https://e.com/p?UTM_SOURCE=x&id=42&fbclid=y&_ga=1"
    assert norm.strip_insignificant_params(url) == "https://e.com/p?id=42"


# article-router.example.py --------------------------------------------------------------

@pytest.fixture
def client():
    return router.app.test_client()


def test_canonical_url_renders_the_article(client):
    res = client.get("/articles/12345/url-design-for-engineers")
    assert res.status_code == 200
    assert b"<h1>URL Design for Engineers</h1>" in res.data
    assert b'rel="canonical" href="http://localhost/articles/12345/url-design-for-engineers"' in res.data


@pytest.mark.parametrize("path, location", [
    ("/articles/12345/old-slug", "/articles/12345/url-design-for-engineers"),
    ("/articles/12345/old-slug?utm_source=news&page=2", "/articles/12345/url-design-for-engineers?utm_source=news&page=2"),
    ("/articles/12345", "/articles/12345/url-design-for-engineers"),
    ("/articles/12345/", "/articles/12345/url-design-for-engineers"),
])
def test_non_canonical_forms_301_to_the_canonical_url(client, path, location):
    res = client.get(path)
    assert (res.status_code, res.headers["Location"]) == (301, location)


def test_unknown_article_is_404(client):
    assert client.get("/articles/999/anything").status_code == 404


def test_article_fields_are_escaped(client, monkeypatch):
    article = router.Article(id=7, slug="x", title="<script>alert(1)</script>", body="")
    monkeypatch.setitem(router._STORE, 7, article)
    assert b"<script>alert(1)" not in client.get("/articles/7/x").data
