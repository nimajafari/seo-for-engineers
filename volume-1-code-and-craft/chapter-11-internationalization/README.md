# Chapter 11, Internationalization and Multilingual SEO Engineering

This directory contains the diagnostic scripts referenced in Chapter
11 of *SEO for Engineers, Volume 1*. The scripts cover the two
internationalization checks engineers most often need beyond what
standard crawlers detect. Validating that an hreflang cluster is a
complete bidirectional graph with correct codes and reachable URLs,
and verifying that locale URLs serve their content directly without
locale-adaptive substitution based on the visitor's language.

## Setup

This chapter has two toolchains, Python and Node.js (22.18 or later).
From this directory:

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

The tests run offline. The Python tests serve sitemaps and hreflang
URLs from a local HTTP server. The Node tests cover the routing
checker's rules without a browser, the redirect Worker on Node's
built-in `Request`/`Response`, and the TypeScript variant helper
through Node's type stripping, so they need no `npm install`.

```bash
python -m pytest -q    # hreflang-validator.py
npm test               # locale-routing-checker.js, the Worker, the variant helper
```

From the repository root, `make test CHAPTER=chapter-11-internationalization`
runs the Python suite and `make test-js-chapter-11-internationalization`
the Node suite.

## Scripts

### `hreflang-validator.py`

A Python script that parses sitemap XML (with sitemap-index support)
and validates the hreflang annotations against the five rules
Chapter 11 identifies as non-negotiable. The script can also fetch
each declared hreflang URL to verify that it returns HTTP 200 and is
not a redirect.

The script runs five validation passes.

- **Bidirectional confirmation.** Every declaration A → B must have
  a corresponding declaration B → A.
- **Self-reference.** Every URL must include a hreflang annotation
  pointing to itself.
- **ISO 639-1 and ISO 3166-1 Alpha-2 codes.** Every hreflang value
  must be `x-default` or a real ISO 639-1 language code, with an
  optional script subtag (`zh-hant`) and an optional ISO 3166-1
  Alpha-2 or UN M.49 region (`en-gb`, `es-419`). The codes are
  checked against the actual lists, so `en-uk` (the UK is `gb`) and
  `jp` (Japanese is `ja`) are errors with a hint, while `uk`
  (Ukrainian) is accepted.
- **x-default presence.** A cluster should include an `x-default`
  annotation. This is recommended rather than required, so it is
  a warning by default and an error with `--require-x-default`.
- **Live URL verification (optional).** With `--check-urls`, the
  script fetches every declared URL (eight at a time) and flags
  annotations that point to redirects, 404s, or other non-200
  responses. A URL used only as `x-default` may redirect, because
  Google documents `x-default` for auto-redirecting locale
  selectors, so that is a warning.

While parsing, it also reports a page that maps one hreflang code to
two different URLs (`conflicting_hreflang`) and hrefs that are not
absolute URLs (`href_not_absolute`).

The script accepts a local sitemap file or a remote sitemap URL.
Sitemaps may be gzipped (`.xml.gz`) or omit the sitemap namespace.
Sitemap indexes are followed up to three levels deep.

Usage:

```bash
# Validate a local sitemap file
python hreflang-validator.py --sitemap sitemap.xml

# Fetch and validate a remote sitemap (or sitemap index)
python hreflang-validator.py --sitemap https://example.com/sitemap.xml

# Include live URL verification
python hreflang-validator.py --sitemap https://example.com/sitemap.xml --check-urls

# Treat a missing x-default as an error instead of a warning
python hreflang-validator.py --sitemap https://example.com/sitemap.xml --require-x-default

# Write the JSON report to a file instead of stdout
python hreflang-validator.py --sitemap https://example.com/sitemap.xml --output report.json
```

A summary goes to stderr and the JSON report to stdout (or the
`--output` file). Exit codes, for use as a CI gate on sitemap
changes:

| Code | Meaning |
|---|---|
| 0 | No errors (warnings allowed) |
| 1 | At least one error |
| 2 | Usage error, the sitemap could not be read, or the only problems are unverified (a child sitemap or live URL could not be fetched) |

### `locale-routing-checker.js`

A Playwright-based script that verifies the rule Chapter 11
establishes as the foundation of multilingual SEO. Locale URLs must
serve their content directly with a 200 status, must not redirect,
and must not adapt to the visitor's language.

Each URL is loaded three times, as an English, a German, and a
Japanese visitor. Every probe sets both the `Accept-Language` header
and the browser locale (`navigator.language`), so both server-side
and client-side locale detection are exercised. For each locale URL
the script verifies the following.

- Every probe gets HTTP 200 with no redirect, either server-side or
  client-side. Redirects of images or scripts on the page do not
  count.
- `<html lang>`, `<title>`, and `<h1>` are the same for every probe,
  so the response is not locale-adaptive.
- `<html lang>` is present and matches the declared locale. The
  locale comes from `--locale`, the `locale` field in the URL file,
  or else the first path segment (`/de/...`, `/en-gb/...`).
- The page has one `<link rel="canonical">`, and it points to the
  request URL, not to another locale.
- The page has a hreflang annotation pointing to its own URL.

Usage:

```bash
# Check a single locale URL
node locale-routing-checker.js --url https://example.com/de/produkt --locale de

# Check several URLs listed in a JSON file
node locale-routing-checker.js --urls urls.json
```

Where `urls.json` is:

```json
[
  { "url": "https://example.com/en/product", "locale": "en" },
  { "url": "https://example.com/de/produkt", "locale": "de" },
  { "url": "https://example.com/fr/produit", "locale": "fr" }
]
```

Progress goes to stderr and the JSON report to stdout. Exit codes:
0 no high-severity findings, 1 at least one, 2 for a usage error or a
URL that could not be loaded (when nothing else failed).

## Reference snippets

### `hreflang-sitemap.example.xml`

A known-good sitemap fixture with four locale variants (`en-us`,
`en-gb`, `de`, `fr`) plus `x-default`. Every URL declares the full
bidirectional alternates set, every URL self-references, and every
code is a valid ISO 639-1 / ISO 3166-1 Alpha-2 code. Designed to be a
clean test input for `hreflang-validator.py` and a copy-pasteable
starting point for your own sitemap structure.

It passes the validator with zero errors and zero warnings:

```bash
python hreflang-validator.py --sitemap hreflang-sitemap.example.xml
```

### `generate-hreflang-variants.example.ts`

Framework-agnostic TypeScript helper that derives the hreflang
variant URLs for the current page from `currentPath` +
`currentLocale`. Works when locale URLs follow a consistent
pattern (same slug across locales, only the leading locale
segment changes). The rest of the path is kept exactly as given,
trailing slash included, so the current locale's variant matches
the page's canonical. A path that does not start with the given
locale throws instead of producing `/en/de/...` URLs. For sites
that translate slugs per locale, the variant mapping must come from
the CMS or database; the chapter discusses this limitation. Also
exports `isSupportedLocale`, a type guard for the `[locale]` route
segment.

### `locale-redirect-worker.example.js`

Cloudflare Worker that handles the first-visit locale redirect
described in the chapter. On a GET or HEAD request to a URL without a
locale prefix, the worker reads `Accept-Language`, picks the best
supported locale (languages marked `q=0` are skipped), and issues a
**302** redirect (not 301, because the destination varies by user)
with `Vary: Accept-Language`. Requests that already carry a locale
prefix pass through unchanged, so the redirect never fires twice
and never creates a loop. Other methods pass through, so form posts
keep their body.

`robots.txt`, sitemaps, `/.well-known/`, and any path ending in a
file extension are never redirected. Crawlers fetch those without
`Accept-Language`, and a redirect of `/robots.txt` to a missing
`/en/robots.txt` makes Google treat the site as having no robots.txt.

The supported locale list and locale-neutral path patterns are
constants at the top of the file. Edit those for your site.

### `next-app-router-i18n.example.tsx`

A combined Next.js 15+ App Router reference showing how locale,
translations, and hreflang annotations compose across a layout,
a page, and `generateMetadata`. In a real project these would
live in three separate files (`app/[locale]/layout.tsx`,
`app/[locale]/product/[slug]/page.tsx`, and that page's
`generateMetadata`); they are colocated here for readability.
Imports `generateHreflangVariants` and `isSupportedLocale` from the
sibling helper, and calls `notFound()` for an unsupported locale
segment, so `/xx/product/widget` is a 404 rather than a 200 page with
`<html lang="xx">`.

Uses the async `params: Promise<{ locale: string; slug: string }>`
shape introduced in Next.js 15, consistent with the App Router
patterns in chapters 8 and 9.

## Primary sources

The scripts and the chapter both reference the same primary sources.
See the top-level [`CITATIONS.md`](../../CITATIONS.md) for the full
list.
