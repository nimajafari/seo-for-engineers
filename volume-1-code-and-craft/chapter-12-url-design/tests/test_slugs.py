"""Tests for example_slug_implementation.py and the conformance harness
in slug-generator-test-suite.py."""

from __future__ import annotations

import sys
import time

import pytest
from conftest import CHAPTER, load_script

sys.path.insert(0, str(CHAPTER))
import example_slug_implementation as slugs

suite = load_script("slug-generator-test-suite.py", "slug_generator_test_suite")


# The reference implementation ----------------------------------------------------

@pytest.mark.parametrize("title, expected", [
    ("Hello World", "hello-world"),
    ("Zürich", "zurich"),
    ("  --Hello,   World!--  ", "hello-world"),
    ("", "untitled"),
    ("!!!", "untitled"),
    ("admin", "admin-2"),
])
def test_generate_slug(title, expected):
    assert slugs.generate_slug(title) == expected


def test_truncates_at_a_word_boundary():
    assert slugs.generate_slug("introduction to python programming", max_length=24) == "introduction-to-python"


def test_collision_suffix_never_doubles_the_hyphen():
    taken = {"abcde-fg"}
    assert slugs.generate_slug("abcde fg", max_length=8, exists_fn=taken.__contains__) == "abcde-2"


def test_collisions_count_up_and_share_the_counter_with_reserved_words():
    taken = {"api-2", "api-3"}
    assert slugs.generate_slug("API", exists_fn=taken.__contains__) == "api-4"
    taken = {"post", "post-2"}
    assert slugs.generate_slug("Post", exists_fn=taken.__contains__) == "post-3"


@pytest.mark.parametrize("title, expected", [
    ("Straße", "strasse"),
    ("Łódź", "lodz"),
    ("Ærø", "aero"),
    ("Đà Nẵng", "da-nang"),
    ("Þingvellir", "thingvellir"),
])
def test_fallback_without_unidecode_folds_latin_letters(monkeypatch, title, expected):
    monkeypatch.setattr(slugs, "HAS_UNIDECODE", False)
    assert slugs.generate_slug(title) == expected


def test_reference_implementation_passes_the_harness(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["suite"])
    assert suite.main() == 0


# The harness ------------------------------------------------------------------------

def keeps_unicode(title, max_length=80, exists_fn=None):
    """Lowercases and hyphenates but keeps non-Latin scripts and cuts mid-word."""
    import re
    slug = re.sub(r"[^\w]+", "-", (title or "").lower()).strip("-") or "untitled"
    return slug[:max_length].rstrip("-")


def results_for(fn, max_length=80):
    cases = suite.TEST_CASES + suite.length_edge_cases(max_length)
    return {c.name: suite.run_single_case(c, fn, max_length)[0] for c in cases}


def test_harness_rejects_non_ascii_non_latin_slugs():
    results = results_for(keeps_unicode)
    for name in ("non_latin_japanese", "non_latin_arabic", "non_latin_greek", "non_latin_russian"):
        assert results[name] is False, name


def test_harness_rejects_mid_word_truncation():
    results = results_for(keeps_unicode)
    assert results["length_long_title"] is False
    assert results["length_one_over_max"] is False
    assert results["length_exactly_max"] is True


@pytest.mark.parametrize("max_length", [10, 25, 80, 200])
def test_length_edge_cases_are_exactly_max_and_one_over(max_length):
    exact, over = suite.length_edge_cases(max_length)
    assert len(slugs.generate_slug(exact.title, max_length=max_length)) == max_length
    assert suite.run_single_case(exact, slugs.generate_slug, max_length)[0]
    assert suite.run_single_case(over, slugs.generate_slug, max_length)[0]


def test_harness_does_not_hide_type_errors_inside_the_function():
    def broken(title, max_length=80):
        raise TypeError("bug inside the slug function")

    ok, _, failures = suite.run_single_case(suite.TEST_CASES[0], broken)
    assert not ok and "bug inside" in failures[0]


def test_harness_calls_functions_without_max_length():
    ok, slug, _ = suite.run_single_case(suite.TEST_CASES[0], lambda title: "hello-world")
    assert ok and slug == "hello-world"


def test_race_case_passes_for_a_slow_implementation():
    """A slow generator widens the check-then-insert window, so the
    harness's IntegrityError retry path runs."""
    def slow(title, max_length=80, exists_fn=None):
        time.sleep(0.01)
        return slugs.generate_slug(title, max_length, exists_fn)

    for _ in range(5):
        ok, failures = suite.run_race_condition_case(slow)
        assert ok, failures


def test_race_case_fails_without_exists_fn():
    ok, _ = suite.run_race_condition_case(lambda title: "same")
    assert not ok


@pytest.mark.parametrize("only", ["collision", "basic,nope", ","])
def test_unknown_only_category_is_a_usage_error(monkeypatch, capsys, only):
    monkeypatch.setattr(sys, "argv", ["suite", "--only", only])
    with pytest.raises(SystemExit) as exc:
        suite.main()
    assert exc.value.code == 2


def test_failing_implementation_exits_one(tmp_path, monkeypatch, capsys):
    (tmp_path / "bad_slugs.py").write_text("def make(title, max_length=80):\n    return title\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(sys, "argv", ["suite", "--module", "bad_slugs", "--function", "make", "--only", "basic"])
    assert suite.main() == 1
