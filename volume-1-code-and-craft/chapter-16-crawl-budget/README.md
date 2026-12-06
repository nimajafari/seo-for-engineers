# Chapter 16, Crawl Budget

This directory contains the diagnostic and remediation scripts
referenced in Chapter 16 of *SEO for Engineers, Volume 1*. The
scripts cover the three operations the chapter argues every
large-site engineering team should be doing routinely. Verifying
that Googlebot traffic in your logs is actually Googlebot,
analyzing the verified traffic to identify crawl waste patterns,
and stripping tracking parameters at the edge so the waste never
accumulates in the first place.

## Setup

The Python scripts use only the standard library and need Python
3.11 or later. From this directory:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

`requirements.txt` installs `certifi`, which `verify-googlebot.py`
uses for its CA certificates when it is present (the python.org macOS
builds ship without a trust store, so the HTTPS fetch fails without
it), and `pytest` for the tests. The Cloudflare Worker needs Node 20
or later only to run its tests.

## Scripts

### `verify-googlebot.py`

A Python script that filters a server access log down to verified
Google crawler requests. Verification follows Google's published method:
the request's `User-Agent` header must contain a recognized Google
crawler product token, and the request's source IP must fall within
the IP ranges Google publishes for that crawler. Either check alone is
insufficient. Spoofed user-agents from arbitrary IPs are common, and a
request from a Google IP is not necessarily a crawler: Google's
user-triggered fetchers and other services send requests from Google
addresses too.

The script:

- Fetches Google's IP range lists from
  `developers.google.com/static/crawling/ipranges/` (the old
  `search/apis/ipranges/googlebot.json` URL now redirects to
  `common-crawlers.json`). Each crawler is checked against the list
  Google publishes it in:

  | List | Crawlers |
  | --- | --- |
  | `common-crawlers.json` | Googlebot, Googlebot-Image, Googlebot-Video, Googlebot-News, GoogleOther (and its -Image and -Video variants) |
  | `special-crawlers.json` | AdsBot-Google, AdsBot-Google-Mobile, Mediapartners-Google, Storebot-Google |
  | `user-triggered-fetchers-google.json` | APIs-Google, FeedFetcher-Google, Google-Read-Aloud |

  `user-triggered-fetchers.json` is deliberately not used: those IPs
  run code that Google's customers control (App Engine, Apps Script),
  so anyone can send any `User-Agent` from them.
- Parses each log line, extracting client IP and `User-Agent`.
  IPv4-mapped IPv6 addresses (`::ffff:66.249.66.1`), which dual-stack
  servers often log, are matched against the IPv4 ranges.
- Emits only the lines where the `User-Agent` names a known crawler
  and the IP is in that crawler's list.
- Reports a summary of accepted vs rejected lines, broken down by
  rejection reason (UA claims a Google crawler but the IP does not
  match, Google crawler IP with another UA, or both), plus the most
  common spoofed user-agents.

The IP range lists are cached for 24 hours in `~/.cache/googlebot-ranges/`
(change it with `--cache-dir`) to avoid hammering Google's endpoint on
every run. If a refresh fails, the stale cached copy is used with a
warning.

Usage:

```bash
# Verify a log file, output to stdout
python verify-googlebot.py --log /var/log/nginx/access.log

# Verify a log file, write filtered output to disk and a summary to stderr
python verify-googlebot.py \
  --log /var/log/nginx/access.log \
  --output /tmp/verified-googlebot.log

# Force a refresh of the cached IP ranges
python verify-googlebot.py \
  --log /var/log/nginx/access.log \
  --refresh-ranges

# Use explicit field positions for a custom log format
python verify-googlebot.py \
  --log /var/log/nginx/access.log \
  --ip-field 1 \
  --ua-field 12

# Print only the summary, no log output
python verify-googlebot.py \
  --log /var/log/nginx/access.log \
  --summary-only
```

By default the IP is the first field and the `User-Agent` is the last
double-quoted field, which fits the NCSA combined format (Apache's
`combined`, nginx's default `combined`). The common log format has no
`User-Agent`, so it cannot be verified. For other formats, pass
`--ip-field` and `--ua-field` as 1-indexed positions after splitting
the line on whitespace; a negative position counts from the end. A
field that starts with a double quote runs to the closing quote, so in
the combined format `--ua-field 12` returns the whole `User-Agent`,
spaces included. Gzipped logs are detected from their content, so
rotated files such as `access.log.2` work whatever their name.

The other Google crawlers in the table (Googlebot-Image, AdsBot,
Storebot, FeedFetcher, and so on) are accepted by default. Pass
`--strict-googlebot` to accept only the `Googlebot` token itself.

Exit codes: `0` when the log was processed (whatever was rejected),
`2` for a usage error, an unreadable log or output file, or a range
list that could not be fetched and has no cached copy.

### `crawl-waste-analyzer.py`

A Python script that consumes a verified Googlebot log (the output
of `verify-googlebot.py`) and produces the standard crawl-waste
diagnostic report from Chapter 16. The script materializes in code
what the chapter's three `awk` queries describe in shell.

The report covers:

- **Status code distribution.** What percentage of Googlebot
  requests returned `200`, `304`, `404`, `410`, `3xx`, `5xx`?
- **Top URL patterns by crawl volume.** Query strings are
  stripped, so all variants of `/products/widget` aggregate under
  a single bucket. The top *N* patterns are reported.
- **Parameter frequency.** Every URL parameter Googlebot
  encountered is counted across all crawls. This is the chapter's
  "first time most teams run it, they find parameters they did
  not know existed" query.
- **Asset-path crawl share.** What fraction of crawl volume is
  going to paths that look like CSS, JS, image, or framework
  assets? A high number is fine, a high number with high asset
  TTFB is a sign Googlebot is being routed past a cache.
- **Soft-`404` candidates.** URLs returning `200` with response
  sizes that fall below a configurable threshold, including empty
  bodies, listed once per URL with the smallest size seen and the
  number of hits. `HEAD` requests are skipped. Empty category or
  search pages typically show up here. Most servers log the bytes
  sent after compression, so set the threshold with that in mind.
- **Redirect ratio.** For each top URL pattern, the ratio of `3xx`
  responses to total requests. A high ratio means Googlebot is
  spending crawl budget walking redirects.
- **Per-URL-pattern response time.** If response times are in the
  log, the script reports p50 and p95 per top URL pattern
  (`ttfb_p50`, `ttfb_p95`) and for the whole site (`ttfb_site`).
  Patterns with significantly higher times than the site are
  crawl-capacity drags. nginx's `$request_time` and Apache's `%D` are
  total response times; nginx's `$upstream_header_time` is closer to
  TTFB. Apache's `%D` is in microseconds.

The output is JSON, structured for ingestion into dashboards or
CI assertions. A human-readable summary is also printed to stderr.

Usage:

```bash
# Analyze a verified Googlebot log
python crawl-waste-analyzer.py --log /tmp/verified-googlebot.log

# Adjust the top-N for URL patterns and parameters
python crawl-waste-analyzer.py \
  --log /tmp/verified-googlebot.log \
  --top-patterns 100 \
  --top-parameters 50

# Set the soft-404 threshold in bytes
python crawl-waste-analyzer.py \
  --log /tmp/verified-googlebot.log \
  --soft-404-threshold 2048

# Specify which log fields contain status, URL, size, and response time
python crawl-waste-analyzer.py \
  --log /tmp/verified-googlebot.log \
  --status-field 9 \
  --url-field 7 \
  --size-field 10 \
  --rtime-field -1

# Write the JSON report to disk
python crawl-waste-analyzer.py \
  --log /tmp/verified-googlebot.log \
  --output /tmp/crawl-waste-report.json
```

Fields are 1-indexed positions after splitting the line on whitespace,
as in the chapter's `awk` queries. The defaults fit the combined
format: in `1.2.3.4 - - [time zone] "GET /x HTTP/1.1" 200 512 ...` the
status is field 9 and the size field 10. The URL comes from the quoted
request line; `--url-field` is only the fallback when there is none. A
response time appended after the `User-Agent` has no fixed position
from the start, because user-agents contain a varying number of
spaces, so address it from the end: `--rtime-field -1` is the last
field. A size of `-` (the common log format's zero bytes) counts as 0.
If no line parses, the summary says so; check the field positions
against your format.

Exit codes: `0` when the report was written, `2` for a usage error or
an unreadable log or output file.

The script does not make policy recommendations. It produces the
data the chapter's decision framework (the four-question tree
in *Fixing crawl waste*) operates on. Reading the JSON output,
spotting patterns that violate the chapter's healthy-crawl
heuristics, and deciding which remediation tool applies is the
engineer's work.

### `strip-tracking-params-worker.js`

The Cloudflare Worker from Chapter 16, packaged for direct
deployment. The worker intercepts every request, checks for any
of a configurable list of tracking parameters in the URL
(`utm_*`, `gclid`, `fbclid`, `mc_cid`, etc.), and if present,
issues a `301` redirect to the same URL with those parameters
removed. The canonical, parameterless URL then responds and is
the only URL that accumulates ranking signals.

This is Layer 2 in the chapter's layered remediation strategy.
It does not replace Layer 1 (do not generate tracking parameters
on internal links) and it should be combined with Layer 3
(self-referencing canonicals on the parameterless URL). What it
does is convert the would-be crawl of a parameterized URL into a
crawl of the canonical, without the canonicalization signal needing
to be learned by Google over time.

The parameter list is exposed as a constant at the top of the
file and is easy to extend. Defaults include the standard UTM
parameters, the major ad platform click IDs (`gclid`, `fbclid`,
`msclkid`, `mc_cid`, `mc_eid`), and a handful of widely abused
internal trackers (`ref`, `source`, `_ga`, `_gl`). `ref` and `source`
are also used by some sites for real features; take them out of the
list if yours reads them. Names are matched case-sensitively (so
`UTM_SOURCE` is left alone), and percent-encoded names
(`utm%5Fsource`) are decoded first.

The redirect removes only the tracking pairs. The rest of the query
string is kept byte for byte, so `?q=a/b%20c&utm_source=x` goes to
`?q=a/b%20c`, not to a re-encoded variant such as `?q=a%2Fb+c` that
would be yet another URL to crawl.

Deploy with Wrangler. `wrangler.jsonc` in this directory names the
Worker, points at the script, and sets the `compatibility_date`
Wrangler requires:

```bash
npx wrangler@4 login
npx wrangler@4 deploy
```

Then bind the worker to the routes you want to protect in the
Cloudflare dashboard, typically `*.example.com/*`. The parameter
check itself is trivially fast, so the Worker adds little latency
on either path.

One consequence to plan for: the `301` happens before the page
loads, so client-side analytics on the landing page never see the
campaign parameters. If you rely on `utm_*` or click IDs for
attribution, record them at the edge (or in a first-party cookie set
on the redirect) before removing them, or remove only the
parameters nothing reads.

The same logic works on other edge platforms (Fastly Compute,
AWS Lambda@Edge, Vercel Edge Functions) with minor syntactic
adjustments. The repo ships only the Cloudflare version because
it is the most common deployment target for this pattern in
practice.

## Wiring into observability

The recommended cadence for these scripts is weekly or monthly,
depending on site scale.

```bash
# Weekly cron job on the log aggregation server (GNU date).
LOG_DATE=$(date -d "1 week ago" +%Y-%m-%d)

python verify-googlebot.py \
  --log /var/log/nginx/access.log.${LOG_DATE}.gz \
  --output /tmp/googlebot-${LOG_DATE}.log

python crawl-waste-analyzer.py \
  --log /tmp/googlebot-${LOG_DATE}.log \
  --output /tmp/crawl-report-${LOG_DATE}.json

# Ship the report into your observability stack.
curl -X POST https://metrics.example.com/crawl-budget \
  -H "Content-Type: application/json" \
  -d @/tmp/crawl-report-${LOG_DATE}.json
```

For event-driven analysis (alerting when crawl waste exceeds a
threshold within a given window), the JSON output of
`crawl-waste-analyzer.py` is the right input. Define thresholds
for the metrics that matter to your site (top-pattern crawl share,
parameter count, soft-404 candidates) and alert on threshold
crossings.

The Cloudflare Worker is one-and-done. Deploy it once, monitor
the redirect count in Cloudflare's analytics for the first week to
confirm it is firing on the patterns you expect, and leave it.
The maintenance cost is zero unless your tracking parameter list
changes.

## Tests

The `tests/` directory holds an offline pytest suite for both Python
scripts; the IP range lists come from a local HTTP server.
`strip-tracking-params-worker.test.js` is a `node:test` suite that
replaces the origin `fetch()` with a stub, so it needs no
`npm install`.

```bash
python -m pytest -q          # with the virtualenv active
node --test
```

From the repository root, `make test CHAPTER=chapter-16-crawl-budget`
runs the Python suite, and `make test-js-chapter-16-crawl-budget` the
Node one.

## Primary sources

The scripts and the chapter both reference the same primary
sources. See the top-level [`CITATIONS.md`](../../CITATIONS.md)
for the full list.