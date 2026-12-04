# Chapter 14, Sitemaps as a Backend Responsibility

This directory contains the diagnostic scripts referenced in Chapter
14 of *SEO for Engineers, Volume 1*. The scripts cover the two
sitemap-layer checks engineering teams most often need beyond what a
standard crawler reports. Auditing a sitemap (or sitemap index)
against the twelve failure modes the chapter catalogues, and
monitoring the accuracy of `<lastmod>` values against actual page
content over time.

## Setup

The scripts in this chapter are Python. From this directory:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## Scripts

### `sitemap-auditor.py`

A Python script that takes a sitemap URL or a sitemap index URL and
audits the response and the contained URLs against the correctness
rules Chapter 14 establishes as engineering standards.

The script runs the following checks at the sitemap level.

- **Content-Type correctness.** Verifies that the sitemap is served
  with an `application/xml` (or compatible) `Content-Type`. Some
  crawlers will fail to parse a sitemap served as `text/html` or
  `application/octet-stream`.
- **Gzip handling.** Detects gzip-compressed sitemaps by their magic
  bytes, decompresses them, and enforces the 50 MB uncompressed-size
  limit while reading, so an oversized or compressed-bomb sitemap is
  never fully loaded. A corrupt or truncated gzip file is an error.
- **Well-formed XML.** Parses the sitemap with `lxml` in a hardened
  configuration (no external entity resolution, no network entity
  loading) and reports parse errors. The root element must be
  `<urlset>` or `<sitemapindex>`; an HTML page served at the sitemap
  URL is an error, and a root outside the sitemaps.org namespace is
  a warning (its entries are still audited).
- **URL count.** Flags sitemaps and sitemap indexes with more than
  50,000 entries, and warns about empty ones. Sitemap indexes recurse
  into their children, each child is checked individually and fetched
  once, and an index listed inside another index is a warning
  because Google does not follow nested indexes.
- **`<lastmod>` format validity.** Validates each `<lastmod>` value
  as a W3C Datetime: `YYYY`, `YYYY-MM`, `YYYY-MM-DD`, or a date and
  time (`hh:mm`, `hh:mm:ss`, or with fractional seconds) with a time
  zone. Impossible dates such as `2026-02-30` are invalid. A value
  more than a day in the future is a warning.
- **`<lastmod>` distribution sanity.** Catches the deploy-timestamp
  bug where every URL in the sitemap carries an identical `<lastmod>`
  equal to the last build time. If the spread between the earliest
  and latest `<lastmod>` across a sitemap of more than ten URLs is
  under one hour, the script flags it as a likely freshness-signal
  failure.

The script runs the following checks against the first `--sample`
URLs of each sitemap.

- **Robots.txt allowance.** Fetches `robots.txt` from each URL's own
  origin and asserts that the URL is crawlable by Googlebot, using
  the RFC 9309 rules Google applies: the `Googlebot` group if there
  is one, otherwise `*`; the longest matching rule wins; `*` and `$`
  wildcards. URLs declared in a sitemap but disallowed in
  `robots.txt` are wasted entries and produce Search Console errors.
  A `robots.txt` that returns 4xx means no restrictions; a 5xx or 429
  is reported once as an error, since Google stops crawling the site
  while it lasts.
- **HTTP status.** Issues a GET against each URL with manual redirect
  handling, walks any redirect chain to its terminus (resolving each
  relative `Location` against the URL that sent it), and reports the
  final status. Non-200 terminal status codes and redirect loops are
  flagged.
- **Redirect chain length.** Reports URLs that resolve only after
  more than one redirect hop. The threshold is configurable.
- **`noindex` directive.** Inspects the response for an
  `X-Robots-Tag` header with `noindex` or `none` (unscoped or for
  `googlebot`; `bingbot: noindex` does not count), and HTML responses
  for a `<meta name="robots">` or `<meta name="googlebot">` tag with
  either directive. Either one on a URL submitted in a sitemap is a
  hard error.
- **Canonical tag match.** Reads the canonical from the
  `<link rel="canonical">` element or the `Link` HTTP header,
  resolves it against the final URL and any `<base href>`, and
  compares it with the sitemap URL. Scheme and host case, default
  ports, and fragments are ignored; the path must match exactly, so
  a trailing-slash mismatch (the dominant pattern) is reported.
  Conflicting canonicals on one page are reported separately.
  `--canonical-form` additionally checks that every sitemap URL
  follows the site's trailing-slash form (paths that end in a file
  name are exempt from `trailing_slash`).
- **Staging-domain leak.** Flags sitemap URLs whose subdomain
  contains `staging`, `stage`, `dev`, `test`, or `preview` (as a word,
  as in `api-dev.example.com`), or whose top-level domain is `.local`,
  `.localhost`, `.test`, `.internal`, or `.invalid`. Registrable
  domains are not checked, so `mysite.dev` and `dev.to` are not
  flagged. This catches the deploy-pipeline bug where staging URLs
  leak into the production sitemap.

The script accepts a sitemap URL or sitemap index URL. Indexes are
followed recursively. Output is structured JSON suitable for CI
gates or dashboard ingestion: a `summary` (sitemaps read, URLs
listed, URLs checked) and the `findings`.

Usage:

```bash
# Audit a sitemap with default settings
python sitemap-auditor.py --sitemap https://example.com/sitemap.xml

# Audit a sitemap index and increase the per-sitemap sample size
python sitemap-auditor.py --sitemap https://example.com/sitemap.xml --sample 200

# Only the sitemap-level checks, no per-URL requests
python sitemap-auditor.py --sitemap https://example.com/sitemap.xml --sample 0

# Tighten the redirect chain threshold to zero hops
python sitemap-auditor.py --sitemap https://example.com/sitemap.xml --max-redirect-hops 0

# Require every sitemap URL to end in a slash
python sitemap-auditor.py --sitemap https://example.com/sitemap.xml --canonical-form trailing_slash

# Write a JSON report
python sitemap-auditor.py --sitemap https://example.com/sitemap.xml --output report.json
```

### `sitemap-freshness-monitor.py`

A Python script that validates whether `<lastmod>` values in a
sitemap correspond to actual content changes, by hashing the visible
page content of a sample of URLs and comparing against a JSON state
file across runs.

The script reports the two failure modes that pure-static analysis
cannot catch.

- **Overactive `<lastmod>`.** A URL's `<lastmod>` advanced between
  runs but the hashed visible content did not change. This is the
  signature of a sitemap generator deriving `<lastmod>` from a
  deploy timestamp or a row-level `updated_at` rather than from a
  content-level timestamp.
- **Stale `<lastmod>`.** The hashed visible content changed between
  runs but `<lastmod>` did not advance. This is the signature of a
  sitemap generator missing a content-change trigger, or of editorial
  edits that bypass the `content_updated_at` update path.

It also warns when a `<lastmod>` moves backwards between runs,
reports `<lastmod>` format validity per URL, and flags URLs with no
`<lastmod>` for informational tracking.

State is persisted as JSON between runs so the script can run on a
schedule (daily, weekly) and accumulate signal. The first `--sample`
URLs of the sitemap are fetched each run; URLs outside the sample,
and URLs that could not be fetched this run, keep their previous
record, so the next successful run compares across the gap. The
state file is written atomically. If it exists but cannot be read,
the script stops with exit code 2 and leaves it untouched; fix or
delete it to start a new baseline.

A custom CSS or XPath selector can be passed to scope the content
hash to a specific region of the page if the default heuristic
(prefer `<main>` or `<article>`, strip `script`, `style`, `nav`,
`header`, `footer`, `aside`, `noscript`, keeping the text around
them) is too broad or too narrow. Each hash records the selector it
was made with, so changing the selector starts a new baseline (an
`info` finding) instead of reporting every URL as stale. State files
from the previous version of this script are re-baselined the same
way on their first run.

Usage:

```bash
# First run, populates the state file
python sitemap-freshness-monitor.py --sitemap https://example.com/sitemap.xml

# Subsequent runs compare against the state file
python sitemap-freshness-monitor.py --sitemap https://example.com/sitemap.xml

# Scope the content hash to a specific selector
python sitemap-freshness-monitor.py \
  --sitemap https://example.com/sitemap.xml \
  --selector "article.post-body"

# Use a custom state file location
python sitemap-freshness-monitor.py \
  --sitemap https://example.com/sitemap.xml \
  --state-file /var/lib/seo-tooling/freshness-state.json

# Write a JSON report
python sitemap-freshness-monitor.py \
  --sitemap https://example.com/sitemap.xml \
  --output report.json
```

Overactive, stale, and regressed `<lastmod>` findings are surfaced as
warnings, which is the appropriate severity for a signal that must
be investigated but is not by itself a deployment blocker.

## Exit codes

Both scripts exit with the same codes, so they can be wired into CI
as a deployment gate.

| Code | Meaning |
| ---- | ------- |
| 0 | No error findings (warnings and info findings may be present). |
| 1 | At least one error finding. |
| 2 | Usage error or unreadable state file, or no errors but some checks could not run because a fetch failed (findings with severity `unverified`). |

## Tests

The `tests/` directory holds an offline pytest suite. Sitemaps, pages,
and `robots.txt` files are served from a local HTTP server, so no test
touches the network. From this directory, with the virtualenv active:

```bash
python -m pytest -q
```

Or from the repository root:

```bash
make test CHAPTER=chapter-14-sitemaps
```

## Primary sources

The scripts and the chapter both reference the same primary sources.
See the top-level [`CITATIONS.md`](../../CITATIONS.md) for the full
list.