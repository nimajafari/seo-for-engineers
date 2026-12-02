# Chapter 12, URL Design as an Engineering Discipline

This directory contains the diagnostic and test scripts referenced
in Chapter 12 of *SEO for Engineers, Volume 1*. The scripts cover
the two URL-design checks that engineering teams most often need
beyond standard crawler output. Validating a population of URLs
against the convention rules the chapter establishes, and
exercising a slug-generation implementation against the edge cases
that bite in production.

## Setup

The scripts in this chapter are Python. Two reference snippets are
TypeScript and JavaScript; their tests need Node.js 22.18 or later
and no `npm install`. From this directory:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## Tests

The tests run offline. The Python tests serve sitemaps from a local
HTTP server and drive the Flask router through its test client. The
Node tests import the TypeScript slug generator through Node's type
stripping and call the Express middleware with stand-in request
objects, so Express is not needed.

```bash
python -m pytest -q    # linter, slug implementation and harness, Python snippets
node --test            # generate-slug.example.ts, trailing-slash-middleware.example.js
```

From the repository root, `make test CHAPTER=chapter-12-url-design`
runs the Python suite and `make test-js-chapter-12-url-design` the
Node suite.

## Scripts

### `url-design-linter.py`

A Python script that takes a sitemap URL (or a list of URLs from a
file) and validates each URL against the URL design rules Chapter
12 establishes as engineering standards.

The script runs the following checks against every URL.

- **Case enforcement.** Every URL path must be lowercase. Mixed-case
  paths are flagged as creating duplicate-content risk.
  Percent-escapes do not count, since RFC 3986 recommends uppercase
  hex (`/caf%C3%A9` is a lowercase path).
- **Trailing slash consistency.** The trailing slash convention is
  configurable (require, forbid, or skip). Once configured, every
  URL must match the convention. Paths ending in a file name
  (`/feed.xml`, `/logo.png`) are exempt when slashes are required.
- **Insignificant query parameters.** URLs in canonical positions
  (sitemap, internal links) must not contain tracking, session, or
  display parameters. The default list is the chapter's
  `INSIGNIFICANT_PARAMS` set (see `url-normalization.example.py`)
  plus `sort`, `order`, `view`, and `display`. Names are matched
  case-insensitively.
- **Reserved slugs in path segments.** Path segments matching
  reserved keywords (admin, api, login, etc.) are flagged as likely
  routing collisions.
- **URL length.** URLs exceeding a configurable maximum length are
  flagged for review. The default threshold is 2048 characters,
  matching the URL length most crawlers and CDNs handle without
  issue.
- **Encoded character density.** URLs with a high percentage of
  percent-encoded characters are flagged, since these often
  indicate the slug-generation step is incorrectly preserving
  characters that should have been transliterated or stripped.
- **Deep nesting.** URLs with more than a configurable number of
  path segments are flagged as fragile, since deep hierarchies
  break on taxonomy changes.

The sitemap can be a URL or a local file, gzipped or not, and a
sitemap index is followed up to three levels deep. A URL file has one
URL per line; blank lines and `#` comments are skipped.

Usage:

```bash
# Lint URLs from a sitemap (or sitemap index)
python url-design-linter.py --sitemap https://example.com/sitemap.xml

# Lint URLs from a file (one per line)
python url-design-linter.py --urls urls.txt

# Require trailing slashes (the default is to forbid them)
python url-design-linter.py --sitemap https://example.com/sitemap.xml --trailing-slash require

# Customize the length and depth thresholds
python url-design-linter.py --sitemap https://example.com/sitemap.xml --max-length 1024 --max-depth 6

# Write the JSON report to a file instead of stdout
python url-design-linter.py --sitemap https://example.com/sitemap.xml --output report.json
```

Exit codes, for use as a CI gate on sitemap changes or on the URL
output of a build pipeline:

| Code | Meaning |
|---|---|
| 0 | No errors (warnings allowed) |
| 1 | At least one error (mixed case, trailing slash, insignificant parameters) |
| 2 | Usage error, the sitemap or URL file could not be read or lists no URLs, or a child sitemap could not be read |

### `slug-generator-test-suite.py`

A Python test suite that exercises a slug-generation function
against the battery of edge cases Chapter 12 identifies as failure
points in production. The script imports a `generate_slug` function
from a module of your choice (configurable on the command line) and
runs each test case against it, reporting which cases pass and
which fail.

The test cases cover the following.

- **Basic input.** Lowercase, hyphen-separation, alphanumeric
  preservation.
- **Diacritic stripping.** Latin-script characters with diacritics
  (Zürich, café, naïve, São Paulo) must produce ASCII output.
- **CJK, Cyrillic, Arabic, and Greek handling.** Non-Latin scripts
  must either transliterate to ASCII (if the implementation supports
  it) or produce a non-empty ASCII slug via fallback (timestamp, hash,
  or a fixed word). An empty slug, or one that keeps the original
  script, is a fail.
- **Reserved word protection.** Titles that would produce reserved
  slugs (admin, api, login, etc.) must be disambiguated, not
  returned as-is.
- **Length truncation.** Long titles must truncate at a word
  boundary, not mid-word. The output must respect the configured
  max length (`--max-length`, default 80).
- **Collision resolution.** Repeated generation against a tracked
  set of existing slugs must produce unique outputs (`slug`,
  `slug-2`, `slug-3`, ...).
- **Race-condition simulation.** Five concurrent attempts to create
  the same slug against a SQLite table with a unique constraint must
  all end up stored under distinct slugs, with any IntegrityError
  handled by retrying through `exists_fn`.
- **Empty and whitespace input.** Empty strings, whitespace-only
  strings, and strings of only punctuation must produce a defined
  fallback slug, not an empty string or an exception.
- **Maximum-length edge cases.** A title that produces exactly the
  max length must be accepted. A title one character over must
  truncate cleanly.

The script is structured so that you can point it at any
`generate_slug` implementation in your codebase and get a pass/fail
report. This makes it usable as both a regression test for an
existing implementation and a conformance test when migrating
between implementations.

The categories are `basic`, `diacritics`, `non_latin`, `reserved`,
`length`, `empty`, `collisions`, and `race`.

Usage:

```bash
# Test the example implementation included in this directory
python slug-generator-test-suite.py --module example_slug_implementation --function generate_slug

# Test your own implementation (the module must be importable)
python slug-generator-test-suite.py --module myapp.slugs --function make_slug

# Run only specific test categories
python slug-generator-test-suite.py --module example_slug_implementation --function generate_slug --only diacritics,collisions,length
```

The script exits 1 if any test case fails, and 2 if the module or
function cannot be loaded or `--only` names an unknown category.

## Reference snippets

Five lift-and-paste files that pair with the slug generator and
URL design linter:

### `generate-slug.example.ts`

TypeScript port of `example_slug_implementation.py` for Node.js
backends. Matches the Python API function-for-function:
folding of letters NFKD cannot decompose (`ß`, `æ`, `ø`, `ł`, `đ`,
`þ`), NFKD + diacritic stripping, lowercase, hyphen-collapse, trim,
word-boundary truncation, `FALLBACK_SLUG` for empty input,
reserved-word protection, and async `existsFn`-based collision
resolution. Reserved-word and collision steps share a counter so
a slug that hits both keeps incrementing rather than restarting, and
a suffix never produces a double hyphen (`abcde--2`). The Python
version applies the same folding when `unidecode` is not installed.

### `canonical-url-generator.example.py`

The `CanonicalConfig` dataclass and `generate_canonical` function
from chapter 12. Each parameter is classified against two lists:
`non_indexable_params` (explicit drop), `indexable_params`
(explicit include, sorted, with multi-values de-duplicated and
sorted), and parameters in neither list are logged and dropped — so
unknown tracking parameters surface in monitoring rather than
leaking into canonical URLs.

Run directly to see a smoke test:

```bash
python canonical-url-generator.example.py
```

### `url-normalization.example.py`

Two independent utilities. `normalize_url(url)` lowercases scheme
and host, drops a default port (`:80`, `:443`), sorts query
parameters alphabetically (including multi-values), strips trailing
slashes from non-root paths, and strips the fragment. The path's
case is left alone. `strip_insignificant_params(url)` removes
tracking, session, and analytics parameters via the
`INSIGNIFICANT_PARAMS` frozenset. Use these when generating
canonical URLs, sitemap entries, or internal links.

Run directly for a smoke test:

```bash
python url-normalization.example.py
```

### `article-router.example.py`

Flask route handler for the `/articles/{id}/{slug}` pattern. The
numeric ID is the true routing key; the slug is cosmetic. A
request with the wrong slug 301-redirects to the canonical slug,
so the system tolerates slug changes without breaking external
links. The redirect keeps the query string, so campaign parameters
survive it. Includes the optional handler for the slug-less form
(`/articles/12345`) that canonicalizes to the full URL.

The `Article` class is stubbed in-memory and the page comes from an
inline template, so the file runs without a database or a templates
folder — replace both with your own:

```bash
flask --app article-router.example.py run
```

### `trailing-slash-middleware.example.js`

Express middleware that 301-redirects a GET or HEAD request for any
non-root path ending in `/` to the same URL without the trailing
slashes, in one hop, preserving the query string. Other methods pass
through, so form posts keep their body. Leading slashes are
collapsed, so `//evil.example/` cannot become an open redirect, and
the redirect is built from `req.originalUrl`, so it also works inside
a mounted router. Apply early in the pipeline, before routing.
Single layer of enforcement (Express app OR CDN, never both —
chapter 12's failure mode 3).

## Primary sources

The scripts and the chapter both reference the same primary sources.
See the top-level [`CITATIONS.md`](../../CITATIONS.md) for the full
list.