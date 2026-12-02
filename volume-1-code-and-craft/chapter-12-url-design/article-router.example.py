#!/usr/bin/env python3
"""
article-router.example.py

Reference Flask route handler for the /articles/{id}/{slug} URL
pattern described in Chapter 12 of SEO for Engineers, Volume 1.
The pattern decouples readability (the slug) from identity (the
numeric ID) so the system tolerates slug changes without breaking
URLs.

How it works:

    GET /articles/12345/url-design-for-engineers
        -> 200 with the rendered article.

    GET /articles/12345/wrong-slug-here?utm_source=news
        -> 301 redirect to /articles/12345/<canonical-slug>?utm_source=news
           (the query string is kept, so campaign tracking survives).

    GET /articles/12345/
    GET /articles/12345
        -> 301 redirect to the full URL, via the optional second
           route at the bottom of this file.

The ID is the routing key; the slug is cosmetic. If the article's
slug changes (via Article.update_slug), the redirect from old to
new slug should also be recorded in a SlugRedirect table so the
old URL still works for inbound external links.

The Article model is an in-memory stub showing the shape the
handler depends on, and the page is rendered from an inline template,
so the file runs as is:

    pip install flask
    flask --app article-router.example.py run

Reference: SEO for Engineers, Volume 1, Chapter 12.
"""

from __future__ import annotations

from dataclasses import dataclass

from flask import Flask, abort, redirect, render_template_string, request, url_for

app = Flask(__name__)


# ---------------------------------------------------------------------------
# Stub model. Replace with your ORM/data layer.
# ---------------------------------------------------------------------------


@dataclass
class Article:
    id: int
    slug: str
    title: str
    body: str

    @classmethod
    def get_or_404(cls, article_id: int) -> "Article":
        """Look up by ID, return the article or abort with 404."""
        article = _STORE.get(article_id)
        if article is None:
            abort(404)
        return article


# Trivial in-memory store so the example runs end to end. Replace
# with SQLAlchemy, Django ORM, or whatever your application uses.
_STORE: dict[int, Article] = {
    12345: Article(
        id=12345,
        slug="url-design-for-engineers",
        title="URL Design for Engineers",
        body="...",
    ),
}


# Stand-in for templates/article.html. Jinja escapes the fields.
ARTICLE_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <title>{{ article.title }}</title>
  <link rel="canonical" href="{{ url_for('article_view', article_id=article.id, slug=article.slug, _external=True) }}">
</head>
<body><h1>{{ article.title }}</h1><p>{{ article.body }}</p></body>
</html>
"""


def canonical_redirect(article: Article):
    """301 to the article's canonical URL, keeping the query string."""
    target = url_for("article_view", article_id=article.id, slug=article.slug)
    if request.query_string:
        target += "?" + request.query_string.decode("latin-1")
    return redirect(target, code=301)


# ---------------------------------------------------------------------------
# The route handler.
# ---------------------------------------------------------------------------


@app.route("/articles/<int:article_id>/<slug>")
def article_view(article_id: int, slug: str):
    """
    Serve the article. If the requested slug does not match the
    canonical slug for this article, 301-redirect to the canonical
    form so search engines consolidate signals.
    """
    article = Article.get_or_404(article_id)

    if slug != article.slug:
        return canonical_redirect(article)

    return render_template_string(ARTICLE_TEMPLATE, article=article)


# ---------------------------------------------------------------------------
# Optional: handle the slug-less form so /articles/12345 also
# canonicalizes to /articles/12345/<canonical-slug>.
# ---------------------------------------------------------------------------


@app.route("/articles/<int:article_id>")
@app.route("/articles/<int:article_id>/")
def article_no_slug(article_id: int):
    return canonical_redirect(Article.get_or_404(article_id))


if __name__ == "__main__":
    # For quick local smoke testing: flask --app article-router.example.py run
    app.run(debug=True)
