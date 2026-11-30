# Chapter 10, Internal Linking as a Graph Problem

This directory contains the diagnostic scripts referenced in Chapter
10 of *SEO for Engineers, Volume 1*. The scripts cover the two
internal-linking checks engineers most often need beyond standard
crawler outputs. Building the directed graph of a site's internal
links and identifying orphan pages and click-depth problems, and
verifying that paginated URL series remain crawlable through
Google-compatible `<a href>` link structures.

## Setup

This chapter has two toolchains, Python and Node.js (20 or later), plus
two Bash scripts that need `curl` and `perl`. From this directory:

Python:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

Node.js:

```bash
npm install
npx playwright install chromium
```

## Tests

The tests run offline. The Python tests serve sitemaps and pages from
a local HTTP server, and also cover `internal-link-validator.sh` and
`check-links.sh`. The Node tests cover the pagination checker's rules
and walk without a browser, so they need no `npm install`.

```bash
python -m pytest -q    # link-graph-analyzer.py, internal-link-validator.sh, check-links.sh
npm test               # pagination-crawlability-checker.js
npm run typecheck      # pagination.example.tsx (after npm install)
```

From the repository root, `make test CHAPTER=chapter-10-internal-linking`
runs the Python suite, `make test-js-chapter-10-internal-linking` the
Node suite, and `make test-sh-chapter-10-internal-linking` the shell
syntax check.

## Scripts

### `link-graph-analyzer.py`

A Python script that takes a crawl export CSV (Screaming Frog,
Sitebulb, Lumar, or any tool that exports source-destination link
pairs) builds the NetworkX directed graph from Chapter 10, and
computes the structural metrics the chapter identifies as actionable.

**Note on scope.** A separate script `link-graph-audit.py` lives in
the Chapter 4 directory and covers PageRank computation, orphan
detection, and depth analysis at a general level. This Chapter 10
script focuses on the orphan-and-depth analysis specifically, with a
more detailed breakdown of click-depth distribution, severity
buckets, and the cross-reference between sitemap-listed URLs and
internally-linked URLs that the chapter introduces. The two scripts
complement rather than duplicate each other.

The script computes the following.

- Total pages and total internal links.
- Click depth from the homepage for every reachable page, with
  distribution buckets (depth 1, 2, 3, 4, 5+).
- Pages with zero inbound internal links (orphans by graph
  definition).
- Pages in the sitemap but absent from the crawl graph (orphans by
  sitemap-vs-graph diff).
- Pages in the graph but unreachable from the homepage.
- A combined `total_at_risk` set: the deduplicated union of zero-inbound
  orphans, pages unreachable from the homepage, and sitemap-only URLs,
  corresponding to Chapter 10's fourth failure mode.
- Top pages by in-degree (most internally linked).
- Top pages by out-degree (most outbound internal links).
- Optional PageRank computation across the internal graph, normalized
  so values sum to 1.

With `--html`, the script also writes a self-contained HTML dashboard
of the same report. It opens in any browser with no server or
dependencies (the report JSON is embedded in the page), renders the
depth distribution, reachability, and top-pages tables, and
auto-surfaces findings such as flat link equity, pages beyond the
depth threshold, orphans, and sitemap-only pages.

The crawl export CSV is expected to have at least two columns,
`source_url` and `target_url`. The legacy names `source` and
`destination` are also accepted for backward compatibility. Column
names are matched case-insensitively and a UTF-8 byte-order mark is
ignored, so Screaming Frog's "All Inlinks" export (`Type`, `Source`,
`Destination`, ...) works as exported; when a `Type` column is present,
only `Hyperlink` rows are kept, not image, CSS, or script references.
An `anchor` column is read if present but is not required.

How the graph is built:

- URLs are normalized before they become nodes: the `#fragment` is
  dropped, so `/p#reviews` and `/p` are one page, and the scheme and
  host are lowercased with a default port removed. Path, query, and
  trailing slash are kept, since they can name different pages.
- Links with either end on a host other than `--homepage`'s are left
  out and counted in `external_links_ignored`, so external links do
  not show up as pages.
- A page's link to itself does not count as inbound, so a page whose
  only link is its own logo or breadcrumb is still an orphan.
- `percent_at_or_below_depth_3` is a share of every page in the graph,
  with pages the homepage cannot reach counting as deeper than 3.
- Sitemaps are matched by element name, so one that omits the
  sitemaps.org namespace still parses, and `.xml.gz` sitemaps are
  decompressed. A child sitemap that fails to load is listed in
  `sitemap_diff.errors`; a top-level sitemap that fails stops the run.

The `source_url` / `target_url` convention matches the column
names used by Chapter 4's `link-graph-audit.py`, so a single
crawl export can feed both tools.

#### Usage

```bash
# Analyze a crawl export
python link-graph-analyzer.py --crawl crawl-export.csv --homepage https://example.com/

# Cross-reference against a sitemap to find sitemap-only orphans
python link-graph-analyzer.py --crawl crawl-export.csv --homepage https://example.com/ --sitemap https://example.com/sitemap.xml

# Include PageRank in the output
python link-graph-analyzer.py --crawl crawl-export.csv --homepage https://example.com/ --pagerank

# Write report to a file
python link-graph-analyzer.py --crawl crawl-export.csv --homepage https://example.com/ --output report.json

# Generate a visual HTML report alongside the JSON
python link-graph-analyzer.py --crawl crawl-export.csv --homepage https://example.com/ --pagerank --output report.json --html report.html
```

Exit codes: 0 no page at risk, 1 at least one page in `total_at_risk`
(no inbound internal links, unreachable from the homepage, or in the
sitemap but not the crawl), 2 usage or input error, including a crawl
export without the needed columns, a sitemap that cannot be read, and
a homepage that is not in the crawl graph (so depth and reachability
could not be analyzed).

### `pagination-crawlability-checker.js`

A Playwright-based script that walks a paginated URL series and
verifies the conditions Chapter 10 establishes as required for
Google-friendly pagination.

For each page in the series the script verifies the following.

- The page returns HTTP 200 without redirecting (a redirect is a
  medium finding; the canonical is compared with the final URL).
- The page has a self-referencing canonical tag, not a canonical
  pointing to page 1.
- The page has at least one crawlable `<a href>` pagination link.
- The pagination links use real anchor elements with `href`
  attributes, not buttons, `javascript:` URLs, or other
  JavaScript-driven navigation.
- Neither the URL nor the pagination links rely on a fragment
  identifier (`#page=2`) for the page parameter.
- (Optional) The page links back to page 1 of the series, as Google's
  documentation suggests as a hint.

A pagination link is an anchor inside a pagination container (a class
or `aria-label` containing "pagination" or "pager", or a `<nav>` whose
`aria-label` mentions pages), an anchor with `rel="next"` or
`rel="prev"`, an anchor whose text or `aria-label` names a page ("Next
»", "Previous", "Page 2", "›"), or a short numeric link. A logo with
`aria-label="Go to homepage"` is not one.

The script walks the series starting from page 1. The next page is
the `rel="next"` link, else a link labelled "next", else the numbered
link one past the current page (the `aria-current="page"` link, or the
`page=N` parameter), so numbered-only pagination is walked too. The
walk stops when there is no next page or `--max-pages` (default 50) is
reached. A next link that leads back to an earlier page is reported as
a high-severity loop.

Each page is read after the load event, once the network goes quiet
(capped at 5 seconds, since analytics beacons can keep it busy
forever) plus half a second.

#### Usage

```bash
# Walk a paginated series starting from page 1
node pagination-crawlability-checker.js https://example.com/category/keyboards

# Cap the walk at 25 pages
node pagination-crawlability-checker.js https://example.com/category/keyboards --max-pages 25

# Require a link back to page 1 from each page
node pagination-crawlability-checker.js https://example.com/category/keyboards --require-page-one-link
```

Exit codes: 0 no high-severity findings, 1 at least one high-severity
finding, 2 usage error (including a `--max-pages` that is not a
positive whole number) or a page that could not be loaded and no
high-severity findings elsewhere. Wire it into CI as a gate for
pagination regressions.

## Reference snippets

### `pagination.example.tsx`

The numbered-pagination React component from the chapter. Renders
real `<a href>` links for first, last, and current ± 2 (with
ellipses between the windows), so Googlebot has a direct path to
any page in the series rather than walking prev/next sequentially.
Page 1 renders without a `?page=1` query string so the canonical
landing form stays `/category`. A one-page gap renders the page link
rather than an ellipsis, and a `baseUrl` that already has a query
string gets `&page=N`. Type-check it with `npm run typecheck`.

### `infinite-scroll-pagination.example.html`

The full HTML + JS implementation of the "infinite scroll backed
by crawlable pagination" pattern. The initial server-rendered HTML
includes a real `<nav class="pagination">` with `<a href="?page=N">`
links Googlebot follows. JS-enabled users get the IntersectionObserver
overlay, which hides the static pagination and uses `history.pushState`
to keep the address bar in sync. Includes a `renderProductCard`
helper that HTML-escapes every user-controlled field before
`insertAdjacentHTML`, since the same sanitization principle from
chapter 9 (JSON-LD injection) applies to any HTML sink. Only one page
is fetched at a time (a quick scroll used to fetch the same page
twice), the observer is re-armed after each page so a short page does
not stall the scroll, and a failed fetch shows the static pagination
again.

### `internal-link-validator.sh`

A Bash CI gate that reads a list of pages, fetches each one, and
asserts that every same-host internal link on the page returns HTTP
200. Pairs with `chapter-08-head-management/canonical-status-check.sh`:
the chapter 8 script checks one specific link per page (the canonical
tag), this one checks every internal anchor.

Usage:

```bash
./internal-link-validator.sh \
    --base-url https://example.com \
    --urls-file urls.txt
```

`urls.txt` holds one page URL per line; blank lines and `#` comments
are skipped.

Link extraction. A Perl extractor (Perl ships with macOS and the usual
Linux CI images, so the same script runs on both) reads every `<a
href>` with double, single, or no quotes, decodes entities such as
`&amp;`, and skips HTML comments and `<script>`, `<style>`, and
`<template>` contents. Each href is resolved against the page's final
URL and any `<base href>`, so relative links (`?page=2`, `child`,
`../sale`) are checked as well as root-relative and absolute ones.
Fragments are dropped, and `mailto:`, `tel:`, `javascript:`, and
`#`-only links are skipped. It is still a regular expression, not an
HTML parser.

Same-host filter. Only links on the `--base-url` host are requested; a
leading `www.` is ignored on both sides.

Status rules. Each listed page is fetched following redirects, and a
page that returns an HTTP error fails without its links being checked.
Each link is requested without following redirects and has to answer
200 itself; a link that redirects fails with its target named. Each
distinct link is requested once per run.

Exit codes: 0 every link returns 200, 1 at least one broken or
redirecting link or failing page, 2 usage error (missing, unreadable,
or empty URL file, a missing flag value, or `curl` or `perl` not
installed).

### `check-links.sh`

The sitemap-driven form of the same check, as the chapter shows it
for CI. It reads the page list from a sitemap (following a sitemap
index one level, and decompressing `.xml.gz`), then runs
`internal-link-validator.sh` on it.

```bash
./check-links.sh https://example.com
./check-links.sh https://example.com https://example.com/sitemap_index.xml
```

The sitemap defaults to `<base-url>/sitemap.xml`. Exit codes are the
validator's, plus 2 for a usage error or a sitemap that lists no URLs.

## Primary sources

The scripts and the chapter both reference the same primary sources.
See the top-level [`CITATIONS.md`](../../CITATIONS.md) for the full
list.
