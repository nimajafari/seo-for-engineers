"""
normalize_query.py

Parameter-order normalization for category page URLs. Two duplicate
URLs with parameters in different orders (?color=black&size=10 vs
?size=10&color=black) produce the same content but split link equity
and double the crawl cost. Normalizing the order server-side and
301-redirecting non-canonical orderings collapses the duplication.

The module provides a framework-agnostic core function plus thin
adapters for Django and Flask. Wire one up to every view that
accepts query parameters.
"""

from __future__ import annotations

import functools
from collections.abc import Callable, Collection
from urllib.parse import parse_qsl, urlencode

from facet_classifier import DEFAULT_TRACKING_PARAMS

# Only these methods are redirected: a 301 turns a POST into a GET and
# drops its body in most clients.
REDIRECT_METHODS = frozenset({"GET", "HEAD"})


def canonicalize_query_string(
    query_string: str,
    preserve_case: Collection[str] = DEFAULT_TRACKING_PARAMS,
) -> str:
    """Return the canonical form of a query string.

    Normalization rules:
      - Parameters sorted alphabetically by key.
      - Values stripped of surrounding whitespace and lowercased,
        except for the parameters in preserve_case (by default the
        tracking and session parameters: click IDs and session IDs
        are case-sensitive, and lowercasing them breaks attribution
        and sessions).
      - Empty values dropped.
      - Multi-valued parameters preserve their original order within key.

    The result is stable: canonicalizing it again returns it unchanged,
    so the redirect cannot loop.
    """
    pairs = parse_qsl(query_string, keep_blank_values=False)

    cleaned = [
        (key, value.strip() if key in preserve_case else value.lower().strip())
        for key, value in pairs
        if value.strip()
    ]

    # Sort by key, but preserve original order of values within a key.
    cleaned.sort(key=lambda kv: kv[0])

    return urlencode(cleaned)


def should_normalize(path: str) -> bool:
    """Predicate controlling which paths get normalization.

    Override to skip paths where parameter order matters semantically:
    signed API endpoints, OAuth flows, payment callbacks. Default is
    to normalize everything.
    """
    return True


def redirect_target(method: str, path: str, raw_query: str) -> str | None:
    """The URL to 301 to, or None when the request should be served.

    `path` must be the full path the client requested, including any
    prefix the app is mounted under.
    """
    if method.upper() not in REDIRECT_METHODS or not raw_query:
        return None
    if not should_normalize(path):
        return None
    canonical_qs = canonicalize_query_string(raw_query)
    if canonical_qs == raw_query:
        return None
    return f"{path}?{canonical_qs}" if canonical_qs else path


# Django adapter
try:
    from django.http import HttpResponsePermanentRedirect

    def normalize_query_redirect(view_func: Callable) -> Callable:
        """Django decorator. 301 to the canonical query order if needed."""
        @functools.wraps(view_func)
        def wrapper(request, *args, **kwargs):
            target = redirect_target(
                request.method, request.path, request.META.get("QUERY_STRING", ""),
            )
            if target is not None:
                return HttpResponsePermanentRedirect(target)
            return view_func(request, *args, **kwargs)

        return wrapper

except ImportError:
    def normalize_query_redirect(_view_func: Callable) -> Callable:
        raise RuntimeError(
            "normalize_query_redirect requires Django. "
            "Install Django (pip install django) or use the framework-agnostic "
            "canonicalize_query_string() directly."
        )


# Flask adapter
try:
    from flask import redirect
    from flask import request as flask_request

    def flask_normalize_query():
        """Flask before_request hook. 301 to the canonical query order."""
        # Browsers send a query as percent-encoded ASCII, but a raw
        # non-UTF-8 byte must not turn into a 500.
        raw_qs = flask_request.query_string.decode("utf-8", errors="replace")
        # script_root is the prefix the app is mounted under (/shop).
        target = redirect_target(
            flask_request.method, flask_request.script_root + flask_request.path, raw_qs,
        )
        if target is not None:
            return redirect(target, code=301)
        return None

except ImportError:
    def flask_normalize_query():
        raise RuntimeError(
            "flask_normalize_query requires Flask. "
            "Install Flask (pip install flask) or use the framework-agnostic "
            "canonicalize_query_string() directly."
        )
