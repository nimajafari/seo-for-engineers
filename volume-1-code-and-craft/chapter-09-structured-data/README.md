# Chapter 9, Structured Data at Scale

This directory contains the diagnostic scripts referenced in Chapter 9
of *SEO for Engineers, Volume 1*. The scripts cover the two checks
engineers most often need beyond Google's Rich Results Test, namely
validating JSON-LD against Google's required-field requirements at
scale, and checking that the values declared in JSON-LD actually match
what is visible on the rendered page.

## Setup

This chapter has two toolchains, Python and Node.js (22.22 or later, or
24.15 or later, as jsdom requires). From this directory:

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

`npm install` covers both Node scripts: Playwright for the
consistency checker, and jsdom, Ajv, and ajv-formats for the CI gate.

## Tests

The tests run offline. The Python tests serve pages from a local HTTP
server. The Node tests cover the pure parts of the scripts and need no
`npm install`, because Playwright, jsdom, and Ajv are only loaded when
a script actually runs; the Ajv schema and jsdom extraction tests are
skipped until `npm install` has added those packages.

```bash
python -m pytest -q    # structured-data-extractor.py
npm test               # schema-consistency-checker.js, ci-validate-structured-data.example.js,
                       # schema-builder.example.ts
```

From the repository root, `make test CHAPTER=chapter-09-structured-data`
runs the Python suite, and `make test-js-chapter-09-structured-data`
runs the Node suite. The builder test imports the `.ts` file directly,
which works because Node 22.18 and later strip TypeScript types on
import.

## Scripts

### `structured-data-extractor.py`

A Python script that fetches a URL (or a list of URLs), extracts all
JSON-LD blocks from the raw HTML response, parses each block, and
validates it against a registry of per-type rules. JSON-LD injected
client-side (by Google Tag Manager, for example) is not in the raw
response; `schema-consistency-checker.js` reads the rendered DOM.

The registry encodes Google's required-field requirements for the
schema types Chapter 9 identifies as highest value:

- `Product` (with nested `Offer`, `AggregateRating`, `Review`)
- `Article`, `NewsArticle`, `BlogPosting`
- `BreadcrumbList`
- `Recipe`
- `Event`
- `LocalBusiness` and its supported subtypes
- `Organization`
- `VideoObject`

It also flags the use of deprecated types (`FAQPage`, `HowTo`,
`SpecialAnnouncement`, `LearningVideo`, `CourseInfo`, `ClaimReview`,
`EstimatedSalary`, `VehicleListing`, `BookActions`, `PracticeProblem`)
which produce dead-code findings, matching Failure Mode 7 from the
chapter.

The script reports findings in three severity buckets.

**High severity.** Invalid JSON syntax, missing required Schema.org or
Google fields for a declared type, deprecated rich-result types,
and unsanitized HTML-significant characters in user-generated string
values (the XSS pattern from Failure Mode 8).

**Medium severity.** Missing strongly recommended fields, missing
`sameAs` on `Organization` (which weakens entity resolution), and
`availability` values outside the Schema.org enumeration.

**Low severity.** Missing optional but valuable fields (e.g.,
`gtin13` on `Product`).

How the markup is read:

- `<script type="application/ld+json">` is matched case-insensitively,
  as browsers match it. Blocks may be a single object, an array, or an
  `@graph`, including nested ones.
- `@type` may be an array, and a full `https://schema.org/Product` or
  `schema:Product` IRI counts as `Product`. Every type is validated.
- Nested nodes are checked too. A deprecated type anywhere in a block
  is flagged (a `FAQPage` as the `mainEntity` of a `WebPage`, say), and
  rich-result types (`Product`, `Recipe`, `Event`, `VideoObject`, the
  Article family) are validated wherever they appear. Supporting nodes
  such as an Article's `publisher` are not held to the top-level
  `Organization` rules.
- An `Offer` may carry its price on a `priceSpecification`. An
  `AggregateOffer` needs `lowPrice` and `priceCurrency`, not `price`.
  `availability` is accepted in the `https://`, `http://`, and bare-name
  forms.
- Every breadcrumb but the last needs an `item` URL, and positions must
  be positive integers (`1` and `"1"` count as duplicates).
- The sanitization check reads the block as it appears in the page
  source. A value escaped as `\u003cscript` is correctly sanitized and
  passes; a literal `<script` or `<!--` is reported. A literal
  `</script>` ends the block early, so it shows up as invalid JSON.
- The page is decoded from its `Content-Type` charset, or from its
  `<meta charset>` when the header names none.
- A page that answers HTTP 400 or above is reported as an error, not
  audited.

Usage:

```bash
# Audit a single URL
python structured-data-extractor.py --url https://example.com/

# Audit a list of URLs (one per line; blank lines and # comments skipped)
python structured-data-extractor.py --urls-file urls.txt

# JSON output to a file
python structured-data-extractor.py --url https://example.com/ --output report.json
```

Exit codes: 0 no high-severity findings, 1 at least one high-severity
finding, 2 usage error (including an unreadable or empty `--urls-file`)
or a URL that could not be audited (network error or HTTP status >=
400) and no high-severity findings elsewhere.

### `schema-consistency-checker.js`

A Playwright-based script that addresses Failure Mode 4, the
content-markup mismatch. It loads a URL, extracts the JSON-LD, and
runs a configurable set of consistency checks comparing values
declared in the JSON-LD against values visible in the rendered DOM.

The default checks cover the most common product-page mismatches.

- `Product.name` in JSON-LD must appear in the page `<h1>`.
- `Offer.price` must appear in the visible text of the page as a whole
  number. The script tries the common formats (`1234.56`, `1,234.56`,
  `1.234,56`, `1 234,56`, and `1,500` for a whole price), but a
  declared `49.99` does not match a visible `$149.99`, and `149.99`
  does not match `$150`. The currency symbol is not compared.
- `Offer.availability` must be consistent with whatever stock-status
  text is visible on the page (the script accepts a configurable
  pattern map, `AVAILABILITY_TEXT_SIGNALS`, between Schema.org
  availability names and text snippets). Phrases match as whole words,
  so "available" never matches "unavailable". Out-of-stock markup on a
  page showing "add to cart" or "in stock" is a high-severity conflict;
  in-stock markup on a page showing "sold out" is a medium one, since a
  related product's badge can say that too.
- `BreadcrumbList` `name` values must each appear in a visible
  `<nav>` landmark.

"Visible" means the rendered text of the page: hidden elements,
`<template>`, and script contents do not count. The page is read after
the load event, once the network goes quiet (capped at 5 seconds,
since analytics beacons can keep it busy forever) plus half a second.

The checks are written to fail closed. A mismatch is reported as a
finding, not silently swallowed.

Usage:

```bash
node schema-consistency-checker.js https://example.com/products/widget

# Multiple URLs
node schema-consistency-checker.js --urls https://example.com/products/widget https://example.com/products/another

# Run only specific checks (name, price, stock, breadcrumb)
node schema-consistency-checker.js https://example.com/products/widget --checks name,price
```

Exit codes: 0 no high-severity findings, 1 at least one high-severity
finding, 2 usage error (including an unknown check name) or a URL that
could not be checked (page load failed or HTTP status >= 400) and no
high-severity findings elsewhere.

## Reference snippets

### `schema-builder.example.ts`

A TypeScript builder module exporting `ProductSchemaBuilder` and
`BreadcrumbSchemaBuilder`, the `SchemaBuilder<T>` interface, and
`serializeJsonLd()`. Each builder owns its required-field validation
and enumeration mapping, and `serializeJsonLd()` owns sanitization
(the full three-character escape of `<`, `>`, and `&`, plus U+2028 and
U+2029), so the rest of the application never assembles raw JSON-LD by
hand. Builders return `null` when required fields are missing, on the
principle that emitting no structured data is always better than
emitting invalid structured data.

```ts
const schema = new ProductSchemaBuilder().build(product);
if (schema) {
  html += `<script type="application/ld+json">${serializeJsonLd(schema)}</script>`;
}
```

Improvements over the chapter version:
- Escaping runs once, on the serialized JSON. Escaping each field
  before `JSON.stringify` doubles the backslash, so a product named
  "Tom & Jerry" reaches Google as the literal text `Tom \u0026 Jerry`.
- `description` is included only when present, so the builder does
  not crash on undefined input.
- `mapAvailability` includes `discontinued -> Discontinued`, matching
  the chapter's Django helper and `structured-data-extractor.py`. An
  unknown status skips the schema rather than declaring `OutOfStock`,
  which would contradict a page that shows the product in stock.
- A product with no image URL or a non-numeric price is skipped, since
  Google requires both.

`schema-builder.example.test.js` checks that serialized output
round-trips to the original text and cannot close the `<script>` tag.

### `ci-validate-structured-data.example.js`

A CI gate script that fetches a list of URLs, extracts every
`<script type="application/ld+json">` block, validates each one
against per-type Ajv schemas, and applies a regression baseline that
asserts which `@type` values each URL template is expected to emit.
Designed to run as a blocking step in CI/CD; exits non-zero on JSON
syntax errors, schema-validation failures, or regressions.

Improvements over the chapter version:

- The `Offer.availability` pattern includes all ten Google-supported
  enum values (`InStock`, `OutOfStock`, `OnlineOnly`, `InStoreOnly`,
  `PreOrder`, `PreSale`, `BackOrder`, `SoldOut`, `Discontinued`,
  `LimitedAvailability`), matching `structured-data-extractor.py`'s
  `VALID_AVAILABILITY`.
- `@context` is checked once per block. Nodes inside an `@graph`, the
  shape Yoast, Rank Math, and most CMS plugins emit, inherit it, so
  they no longer fail for not repeating it.
- `offers` may be an array, an `AggregateOffer` (`lowPrice` instead of
  `price`), or carry its price on a `priceSpecification`.
  `aggregateRating` may use `ratingCount` instead of `reviewCount`, on
  any rating scale, and numbers may be strings, as Google accepts.
- Every problem on a URL is reported, not only the first.

Install: `npm install` in this directory (see Setup).

Usage:

```bash
node ci-validate-structured-data.example.js \
  --base-url http://localhost:3000 \
  --url /products/sample-product \
  --url /blog/sample-article \
  --url /
```

`--url` paths are appended to `--base-url`, keeping any path prefix on
it. Regression templates match the path with the query string and a
trailing slash ignored.

Exit codes: 0 every URL passed, 1 at least one URL failed validation
or a regression check, 2 usage error, missing dependencies, or a URL
that could not be fetched (network error or HTTP status >= 400) and no
validation failures elsewhere.

### `examples/`

Four reference JSON-LD documents, complete, copy-pasteable markup
that satisfies Google's required-field requirements for each type.
Useful as starting points for new pages and as fixtures for test
suites that ingest known-good schema documents. The test suites check
that each one passes `structured-data-extractor.py` with no findings,
and that the product and breadcrumb examples pass the CI gate's Ajv
schemas.

| File | Type | Notes |
| --- | --- | --- |
| `product.example.json` | `Product` | Includes nested `Offer`, `shippingDetails`, `hasMerchantReturnPolicy`, `aggregateRating`, and a `Review` array. Covers the full feature surface of Google's Merchant Listings rich-results requirements. |
| `article.example.json` | `Article` | Includes typed `author` with `sameAs` Knowledge-Graph anchors, `publisher` with logo, `datePublished` / `dateModified`, and `mainEntityOfPage`. |
| `local-business.example.json` | `Restaurant` (`LocalBusiness` subtype) | Includes `PostalAddress`, `GeoCoordinates`, weekday + weekend `openingHoursSpecification`, `servesCuisine`, `priceRange`. |
| `breadcrumb-list.example.json` | `BreadcrumbList` | Three-level navigation hierarchy with `ListItem` entries. |

## Primary sources

The scripts and the chapter both reference the same primary sources.
See the top-level [`CITATIONS.md`](../../CITATIONS.md) for the full
list.
