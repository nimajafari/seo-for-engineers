# Chapter 13, HTTP Fundamentals for SEO

This directory contains the diagnostic scripts referenced in Chapter
13 of *SEO for Engineers, Volume 1*. The scripts cover the two
HTTP-layer checks engineering teams most often need beyond what a
standard crawler reports. Auditing the HTTP responses of a
population of URLs against the chapter's correctness rules, and
monitoring TLS certificate validity, chain completeness, SAN
coverage, and OCSP stapling status across a hostname inventory.

## Setup

The scripts in this chapter are Python. From this directory:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## Tests

The tests run offline. The auditor's page checks run on hand-built
responses, and its redirect, sitemap, and conditional-request tests
use a local HTTP server. The certificate monitor's tests build a
throwaway PKI (root, intermediates, leaves, OCSP responses) with
`cryptography`, and a few end-to-end tests serve it with
`openssl s_server` on localhost; those are skipped when the `openssl`
CLI is missing.

```bash
python -m pytest -q
```

From the repository root, `make test CHAPTER=chapter-13-http-fundamentals`
runs the same suite.

## Scripts

### `http-response-auditor.py`

A Python script that takes a sitemap URL or a list of URLs and
audits the HTTP response of each one against the rules Chapter 13
establishes as engineering standards.

The script runs the following checks against every URL.

- **Status code correctness.** Flags soft-404 patterns (200
  responses containing "not found" language in a short body), any
  4xx on a URL declared in the sitemap (404, 410, 403, ...), sitemap
  URLs that redirect (list the final URL instead), and 5xx responses.
- **Redirect chain length.** Walks redirects manually and reports
  chains longer than 1 hop (the final 200 or 404 is not a hop). The
  threshold is configurable. Redirect loops, a redirect with no
  `Location`, and more than 10 redirects are reported by name.
- **Redirect type correctness.** Flags temporary redirects (302, 303,
  307) on patterns that should be 301 (HTTP-to-HTTPS, www
  normalization, trailing slash normalization).
- **Cache header anomalies.** Flags `Cache-Control: no-store` on
  HTML responses (which disables bfcache), missing or stale
  `Last-Modified` and `ETag` headers, and `Cache-Control: max-age`
  values that are inappropriately long for HTML content.
- **Robots directive leakage.** Flags `noindex` or `none` in the
  `X-Robots-Tag` header (unscoped or for `googlebot`) and in
  `<meta name="robots">` or `<meta name="googlebot">`, in any case.
  The most damaging staging-to-production failure mode the chapter
  describes.
- **Mixed content on HTTPS pages.** Scans the HTML of pages whose
  final URL is HTTPS for subresources loaded over `http://` (`src`,
  `srcset`, `<object data>`, and stylesheet, icon, preload, and
  manifest links). References that are not loaded, such as
  `rel="canonical"` or `rel="alternate"`, do not count. A form that
  posts to `http://` is a warning.
- **Conditional request support.** Issues a follow-up request with
  `If-Modified-Since` and `If-None-Match` headers and verifies that
  the server returns 304 when the content has not changed.
- **Canonical signal conflicts.** Compares the `<link rel=
  "canonical">` element (resolved against the final URL and any
  `<base href>`) to any `Link: rel="canonical"` HTTP header and flags
  disagreements, and flags pages with more than one HTML canonical.
- **Content-Type correctness.** Verifies that HTML responses
  declare `text/html` with a charset, XML sitemaps declare
  `application/xml`, and robots.txt declares `text/plain`.

The script accepts either a sitemap (URL or local file, gzipped or
not) or a URL list file. Sitemap indexes are followed up to three
levels deep. Output is structured JSON suitable for CI gates or
dashboard ingestion.

Usage:

```bash
# Audit URLs from a sitemap
python http-response-auditor.py --sitemap https://example.com/sitemap.xml

# Audit URLs from a file (one per line, # comments allowed)
python http-response-auditor.py --urls urls.txt

# Customize the redirect chain threshold (default is 1, single-hop only)
python http-response-auditor.py --sitemap https://example.com/sitemap.xml --max-redirect-hops 2

# Skip conditional-request verification (faster, half the requests)
python http-response-auditor.py --sitemap https://example.com/sitemap.xml --skip-conditional

# Limit the audit to the first N URLs (useful for large sitemaps)
python http-response-auditor.py --sitemap https://example.com/sitemap.xml --limit 500

# Write the JSON report to a file instead of stdout
python http-response-auditor.py --sitemap https://example.com/sitemap.xml --output report.json
```

Exit codes, for use as a CI deployment gate:

| Code | Meaning |
|---|---|
| 0 | No errors (warnings allowed) |
| 1 | At least one error |
| 2 | Usage error, the sitemap or URL file could not be read or lists no URLs, or the only problems are unverified (a URL or child sitemap that could not be fetched) |

### `cert-and-stapling-monitor.py`

A Python script that connects to a list of hostnames over TLS and
verifies the certificate validity conditions Chapter 13 identifies
as the highest-risk failure modes for HTTPS infrastructure.

**Requires the `openssl` CLI on PATH** in addition to the Python
dependencies in `requirements.txt`. The script shells out to
`openssl s_client -showcerts -status`, once per host, for full-chain
extraction and OCSP stapling probing. OpenSSL 3.x and LibreSSL both
work. Most macOS and Linux systems ship with it; on minimal
Docker images install it explicitly (`apk add openssl` on Alpine,
`apt-get install openssl` on Debian and Ubuntu).

The script runs the following checks against every hostname.

- **Certificate expiry window.** Reports days remaining until
  expiry. Two configurable thresholds produce a warning (default 30
  days) or an error (default 7 days); an expired or not-yet-valid
  certificate is an error.
- **SAN hostname coverage.** Verifies that the hostname being
  checked appears in the certificate's Subject Alternative Name
  list, accounting for single-label wildcards.
- **Chain completeness.** Connects without using any local
  intermediate cache and verifies that the server presents the
  intermediates, and that each certificate it sends is signed by the
  next one. Flags servers that send only the leaf certificate, or the
  wrong intermediate (the classic "works in Chrome on macOS, fails
  everywhere else" failure mode).
- **OCSP stapling status.** Requests a stapled OCSP response and
  reports whether the server returned one. A staple that says
  `revoked` is an error; a staple past its `Next Update` is stale
  (an error with Must-Staple, otherwise a warning). A missing staple
  is a warning only when the certificate names an OCSP responder;
  certificates without one, such as Let's Encrypt certificates since
  Let's Encrypt ended OCSP in 2025, are not flagged.
- **Must-Staple extension presence.** Detects the TLS Feature
  extension (OID 1.3.6.1.5.5.7.1.24) and flags hostnames carrying
  Must-Staple certificates without working stapling, the most
  dangerous configuration the chapter describes.
- **Trust anchor age.** For certificates issued before March 15,
  2026, the maximum allowed validity is 398 days. For certificates
  issued on or after that date it drops to 200 days, then 100 days
  (March 15, 2027) and 47 days (March 15, 2029) per CA/Browser
  Forum Ballot SC-081v3. The script reports certificates whose
  notBefore-to-notAfter window exceeds the maximum applicable at
  the issuance date, which is a CA misissuance signal worth
  monitoring.

The script accepts hostnames from `--host` (repeatable) or a file,
one per line. Each may be `host`, `host:port`, or a URL, and
internationalized names are converted to their ASCII form. It is
suitable for running as a scheduled CI job or external monitor.

Usage:

```bash
# Check a single hostname
python cert-and-stapling-monitor.py --host example.com

# Check a non-standard port
python cert-and-stapling-monitor.py --host example.com:8443

# Check multiple hostnames from a file
python cert-and-stapling-monitor.py --hosts-file hosts.txt

# Customize the expiry thresholds
python cert-and-stapling-monitor.py --hosts-file hosts.txt --warn-days 21 --error-days 5

# Write the JSON report to a file instead of stdout
python cert-and-stapling-monitor.py --hosts-file hosts.txt --output report.json
```

Exit codes: 0 no errors, 1 at least one error (an unreachable host
counts as `tls_handshake_failed`), 2 usage error.

## Primary sources

The scripts and the chapter both reference the same primary sources.
See the top-level [`CITATIONS.md`](../../CITATIONS.md) for the full
list.