"""Tests for normalize_query.py. The Django and Flask adapter tests run
when those frameworks are installed and are skipped otherwise."""

from __future__ import annotations

import importlib

import pytest

import normalize_query as nq


@pytest.mark.parametrize(("raw", "canonical"), [
    ("size=10&color=black", "color=black&size=10"),
    ("color=Black", "color=black"),
    ("color=&size=10", "size=10"),
    ("b=2&a=1&b=1", "a=1&b=2&b=1"),
    ("q=a%20b", "q=a+b"),
    ("", ""),
])
def test_canonicalize(raw, canonical):
    assert nq.canonicalize_query_string(raw) == canonical


def test_tracking_and_session_values_keep_their_case():
    raw = "gclid=Cj0KCQiA_AbC&PHPSESSID=AbC123&color=Black"
    assert nq.canonicalize_query_string(raw) == "PHPSESSID=AbC123&color=black&gclid=Cj0KCQiA_AbC"


def test_preserve_case_is_configurable():
    assert nq.canonicalize_query_string("token=AbC", preserve_case={"token"}) == "token=AbC"


@pytest.mark.parametrize("raw", [
    "Q=Caf%C3%A9&a=+x+", "a=1&&b=%2B", "k%5B%5D=V&k%5B%5D=w", "x=%FF", "a=%E2%80%AF",
    "gclid=AbC&sid=XyZ&sort=Desc", "flag&b=1", "a+b=C+D",
])
def test_canonical_form_is_stable(raw):
    once = nq.canonicalize_query_string(raw)
    assert nq.canonicalize_query_string(once) == once


@pytest.mark.parametrize(("method", "expected"), [
    ("GET", "/c?a=1&b=2"), ("HEAD", "/c?a=1&b=2"), ("get", "/c?a=1&b=2"),
    ("POST", None), ("PUT", None), ("DELETE", None),
])
def test_only_get_and_head_are_redirected(method, expected):
    assert nq.redirect_target(method, "/c", "b=2&a=1") == expected


def test_no_redirect_when_canonical_or_empty():
    assert nq.redirect_target("GET", "/c", "a=1&b=2") is None
    assert nq.redirect_target("GET", "/c", "") is None


def test_redirect_drops_an_all_empty_query():
    assert nq.redirect_target("GET", "/c", "color=") == "/c"


def test_should_normalize_can_exempt_paths(monkeypatch):
    monkeypatch.setattr(nq, "should_normalize", lambda path: not path.startswith("/oauth"))
    assert nq.redirect_target("GET", "/oauth/cb", "b=2&a=1") is None
    assert nq.redirect_target("GET", "/c", "b=2&a=1") == "/c?a=1&b=2"


def _django():
    django = pytest.importorskip("django")
    from django.conf import settings
    if not settings.configured:
        settings.configure(ALLOWED_HOSTS=["*"], SECRET_KEY="test", MIDDLEWARE=[])
        django.setup()
    from django.http import HttpResponse
    from django.test import RequestFactory
    module = importlib.reload(nq)
    return module.normalize_query_redirect(lambda request: HttpResponse("ok")), RequestFactory()


def test_django_adapter():
    view, rf = _django()
    response = view(rf.get("/search?b=2&a=1"))
    assert (response.status_code, response["Location"]) == (301, "/search?a=1&b=2")
    assert view(rf.post("/search?b=2&a=1", {"x": "1"})).status_code == 200
    assert view(rf.get("/search?a=1&b=2")).status_code == 200


def _flask_client():
    flask = pytest.importorskip("flask")
    module = importlib.reload(nq)
    app = flask.Flask(__name__)
    app.before_request(module.flask_normalize_query)

    @app.route("/category/<slug>", methods=["GET", "POST"])
    def category(slug):
        return "ok"

    return app.test_client()


def test_flask_adapter():
    client = _flask_client()
    response = client.get("/category/shoes?b=2&a=1")
    assert (response.status_code, response.headers["Location"]) == (301, "/category/shoes?a=1&b=2")
    assert client.post("/category/shoes?b=2&a=1", data={"x": "1"}).status_code == 200


def test_flask_adapter_keeps_the_mount_prefix():
    response = _flask_client().get("/category/shoes?b=2&a=1", environ_overrides={"SCRIPT_NAME": "/shop"})
    assert response.headers["Location"] == "/shop/category/shoes?a=1&b=2"


def test_flask_adapter_survives_a_non_utf8_byte():
    client = _flask_client()
    response = client.get("/category/shoes", environ_overrides={"QUERY_STRING": "q=caf\xe9&a=1"})
    assert response.status_code == 301
    assert client.get(response.headers["Location"]).status_code == 200


def test_missing_framework_raises_a_clear_error():
    try:
        import django  # noqa: F401
    except ImportError:
        with pytest.raises(RuntimeError, match="requires Django"):
            nq.normalize_query_redirect(lambda request: None)
    else:
        pytest.skip("Django is installed")
