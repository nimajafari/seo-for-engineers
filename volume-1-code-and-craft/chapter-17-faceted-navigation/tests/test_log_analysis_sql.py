"""Check the URL classification in facet_log_analysis.sql. The regexes
are simple enough that Python's re gives the same answers as RE2
(BigQuery's engine), so the CASE expressions are evaluated here."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

SQL = (Path(__file__).resolve().parent.parent / "facet_log_analysis.sql").read_text()
WHEN_RE = re.compile(r"WHEN regexp_contains\(request_uri, r'(.*?)'\)\s+THEN '(\w+)'")


def case_blocks():
    return re.findall(r"CASE\n(.*?)END AS url_class", SQL, re.DOTALL)


def classify(uri, block):
    for pattern, label in WHEN_RE.findall(block):
        if re.search(pattern, uri):
            return label
    return "clean_url"


@pytest.mark.parametrize(("uri", "expected"), [
    ("/category/shoes", "clean_url"),
    ("/blog/utm_guide", "clean_url"),
    ("/reviews/view=grid", "clean_url"),
    ("/category/shoes?utm_source=x", "tracking"),
    ("/category/shoes?color=red&utm_campaign=x", "tracking"),
    ("/category/shoes?gclid=Cj0", "tracking"),
    ("/category/shoes?fbclid=IwA", "tracking"),
    ("/category/shoes?ref=utm_spring", "single_facet"),
    ("/category/shoes?sessionid=1", "session"),
    ("/category/shoes;jsessionid=ABC", "session"),
    ("/category/shoes?PHPSESSID=1", "session"),
    ("/category/shoes?psid=1", "single_facet"),
    ("/category/shoes?sort=price", "sort"),
    ("/category/shoes?per_page=48", "per_page"),
    ("/category/shoes?view=grid", "view"),
    ("/category/shoes?page=2", "pagination"),
    ("/category/shoes?color=black", "single_facet"),
    ("/category/shoes?color=black&size=10", "multi_facet"),
])
def test_query_1_classification(uri, expected):
    assert classify(uri, case_blocks()[0]) == expected


def test_query_2_uses_the_same_classification():
    blocks = case_blocks()
    assert len(blocks) == 2
    assert WHEN_RE.findall(blocks[0]) == WHEN_RE.findall(blocks[1])
