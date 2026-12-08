# Chapter 18, Log File Analysis for Backend Engineers

This directory contains the production pipeline and analytical
queries referenced in Chapter 18 of *SEO for Engineers, Volume 1*.
The artifacts here implement the chapter's central recommendation:
treat crawler logs as a first-class observability signal, enriched
once and queried many times, with verified crawler identity as a
column on every log line.

Five artifacts cover the chapter's full pipeline. The enrichment
script and multi-bot verifier are the production shipping core. The
log parser handles the format conversion most teams need before they
can use either. The SQL queries are the analytical layer, ready to
run against any standard log table. Each piece maps to a specific
section of the chapter, so a reader can trace any artifact back to
the prose that motivates it.

Upstream of all of them, the [`log-formats/`](log-formats/) configs
ship the recommended server log formats that produce the logs
`parse_logs.py` consumes, because none of this works if the logs
aren't captured correctly in the first place.

## Setup

The scripts in this chapter are Python. From this directory:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
```

## Producing the logs (`log-formats/`)

Before any analysis is possible, the server has to emit logs in a
format that carries the fields SEO analysis needs. Section 18.2 of
the chapter gives the configs; they ship here as reference snippets:

- **`log-formats/nginx-seo.conf`** — two nginx `log_format` blocks.
  `seo_json` is the recommended one (the chapter's guidance is to
  emit JSON if you are configuring logging today); its keys are
  exactly what `parse_logs.py`'s JSON reader (`--format nginx_json`)
  expects. `seo_combined` is the legacy Combined-style fallback
  (`--format nginx`). Both add `$request_time` and
  `$upstream_response_time` (slow responses to Googlebot reduce
  crawl budget) and use the ISO 8601 `$time_iso8601` timestamp.
- **`log-formats/apache-seo.conf`** — the Apache `LogFormat`
  equivalent, parsed with `--format apache`. Its `%D` request time is
  in microseconds, which that format converts to seconds; the Combined
  reader would take it for seconds, so pass `--format apache`
  explicitly (autodetection cannot tell the two apart).

These close the loop: the output of these configs is exactly what
`parse_logs.py` reads and normalizes for the rest of the pipeline.

## Scripts

### `parse_logs.py`

A log format converter that reads NCSA Combined, nginx default,
nginx JSON, Apache, AWS ALB, and Cloudflare Logpush formats, and
emits a normalized JSON Lines stream suitable for ingestion by
DuckDB, BigQuery, ClickHouse, or any other engine that consumes
JSON.

| `--format`   | Input                                                         |
| ------------ | ------------------------------------------------------------- |
| `combined`   | NCSA Combined; an optional request time (seconds) at the end  |
| `nginx`      | nginx `combined` or the chapter's `seo_combined` (adds host)  |
| `nginx_json` | the chapter's `seo_json`, or any JSON with the same keys      |
| `apache`     | the chapter's Apache `seo_combined` (`%D` in microseconds)    |
| `alb`        | AWS Application Load Balancer access logs                     |
| `cloudflare` | Cloudflare Logpush HTTP requests (unixnano, unix or RFC 3339) |

The normalized schema is the union of fields Chapter 18 references
across its analytical queries:

| Field          | Type    | Notes                                |
| -------------- | ------- | ------------------------------------ |
| `timestamp`    | string  | ISO 8601 UTC                         |
| `remote_addr`  | string  | client IP                            |
| `method`       | string  | HTTP method                          |
| `host`         | string  | request hostname, `''` if not logged |
| `uri`          | string  | full URI including query string      |
| `path`         | string  | URI with query string stripped       |
| `status`       | integer | HTTP status code                     |
| `bytes_sent`   | integer | response body size                   |
| `referer`      | string  | may be empty                         |
| `user_agent`   | string  | raw User-Agent header                |
| `request_time` | float   | total request time in seconds, or null |

Usage from the command line:

```bash
# Convert an nginx log to JSON Lines (format autodetected)
python parse_logs.py --input /var/log/nginx/access.log

# Explicit format, gzipped input, write to disk
python parse_logs.py \
  --format nginx_json \
  --input access.log.gz \
  --output normalized.ndjson

# Apache with log-formats/apache-seo.conf (always pass --format apache)
python parse_logs.py --format apache --input /var/log/apache2/access.log

# AWS ALB logs from S3 (read with awscli, pipe through; gzip on
# stdin is detected too)
aws s3 cp s3://my-bucket/AWSLogs/.../access.log.gz - \
  | python parse_logs.py --format alb --input -

# Cloudflare Logpush (already JSON; this normalizes the field names).
# Quote a glob to read several files in name order.
python parse_logs.py --format cloudflare --input 'logpush/*.ndjson.gz'
```

Gzip is detected from the content, so rotated files such as
`access.log.1` work whatever their name. Format autodetection looks
at the first non-blank line and picks the parser; pass `--format`
explicitly when autodetection is wrong (always for Apache, and for
ambiguous custom formats). ALB logs record the absolute URL, so the
parser splits it into `host` and a relative `uri`; the request time
is the sum of the three ALB processing times.

Bad lines are counted, and the first ten are printed to stderr; the
script continues processing the rest of the input. This is
intentional. A malformed line in the middle of a 50 GB log file
should not stop the enrichment. The exit status is 0 when at least
one line parsed, 1 when none did, and 2 when an input cannot be
read.

### `enrich_logs.py`

The DuckDB enrichment pipeline from Chapter 18 section 18.4.2,
productized. Reads normalized JSON Lines (the output of
`parse_logs.py`, or any equivalent format), verifies crawler
identity by IP against published IP ranges, extracts the path from
the URI, and writes compressed Parquet. The enrich-once-query-many
pattern the chapter argues for.

The script:

- Fetches and caches Google, Bing, Apple, OpenAI, and Anthropic
  crawler IP ranges via `verify_crawler.py`. Cache TTL is 24 hours;
  when a fetch fails, an expired cached copy is used. If a list can
  be neither fetched nor found in the cache, the script exits 2
  instead of writing a day of data in which that crawler's traffic
  looks unverified (`--allow-missing-ranges` turns this into a
  warning).
- Adds a `verified_crawler` column (one of `googlebot`,
  `special-crawlers`, `user-triggered-fetchers`, `bingbot`,
  `applebot`, `gptbot`, `oai_searchbot`, `chatgpt_user`,
  `claudebot`, or `''`).
- Adds a `crawler_purpose` column (`search`, `ai_training`,
  `ai_search`, or `''`) so analyses can split search crawlers
  from AI crawlers.
- Adds a `verified_googlebot` boolean (`verified_crawler IN
  ('googlebot', 'special-crawlers')`) for the queries in
  `crawl_analytics.sql`.
- Extracts the `path` from `uri` using a SQL regex, dropping query
  strings, so aggregations group correctly.
- Stores `timestamp` as UTC, whatever the machine's time zone, and
  declares every input column's type, so a file whose `request_time`
  is all null still produces a `DOUBLE` column.
- Truncates the last octet of IPv4 (last 80 bits of IPv6) addresses
  after verification, per the chapter's GDPR-conscious anonymization
  pattern in section 18.10.7. Disabled with `--no-anonymize` if you
  need the full IP for incident investigation.
- Computes `verify_crawler(remote_addr)` once per row inside a CTE
  rather than three times in the outer SELECT, so the Python UDF
  fires once per log line, not three times. Results are memoized
  per address, so repeat visitors cost a dictionary lookup.
- Writes ZSTD-compressed Parquet. A month of mid-size e-commerce
  logs (~10 GB JSON) compresses to ~800 MB.

Usage:

```bash
# Default: read JSON Lines, write Parquet
python enrich_logs.py \
  --input normalized.ndjson \
  --output enriched.parquet

# Process a glob of daily logs
python enrich_logs.py \
  --input 'logs/raw/access-2026-04-*.ndjson.gz' \
  --output logs/enriched/2026-04.parquet

# Keep full IP addresses (incident investigation, scoped access)
python enrich_logs.py \
  --input normalized.ndjson \
  --output enriched.parquet \
  --no-anonymize

# Override the default crawler set
python enrich_logs.py \
  --input normalized.ndjson \
  --output enriched.parquet \
  --crawlers googlebot,bingbot
```

`--cache-dir` moves the IP-range cache (default
`~/.cache/seo-crawler-ranges/`). Unknown crawler names, unreadable
input and unavailable ranges exit 2. The script depends on `duckdb`
and `numpy` (DuckDB's Python UDFs need it), plus `certifi` for the
range downloads, all installed in Setup.

### `verify_crawler.py`

A multi-bot extension of Chapter 16's `verify-googlebot.py`. The
Chapter 16 script handles Google's crawler family. This one extends
the same IP-range verification approach to Bing, Apple, OpenAI, and
Anthropic, which the chapter touches on in section 18.3.

The module exposes:

- `load_all_crawlers(filter_names=None, cache_dir=None, strict=False)`
  — load IP ranges for every registered crawler (or the named
  subset; unknown names raise `ValueError`), with 24-hour on-disk
  caching under `~/.cache/seo-crawler-ranges/` and a fallback to an
  expired cached copy when a fetch fails. With `strict=True`, a list
  that is neither fetchable nor cached raises `RangesUnavailable`.
  Returns a dict keyed by crawler name.
- `classify_ip(ip, crawlers)` — return the verified crawler name
  that owns `ip`, or `None`. IPv4-mapped IPv6 addresses
  (`::ffff:66.249.66.1`, as dual-stack servers log them) are
  unwrapped first. `make_classifier(crawlers)` returns a memoized
  version for bulk use.
- `Crawler` dataclass — exposes `.name`, `.purpose`, `.ua_tokens`,
  `.ranges_urls`, `.networks`. `enrich_logs.py` reads `.purpose` to
  populate the `crawler_purpose` column.

The crawler registry is opinionated. Every entry points at the
crawler operator's published list, all in Google's
`{"prefixes": [...]}` shape:

| Name                      | Lists                                                        |
| ------------------------- | ------------------------------------------------------------ |
| `googlebot`               | Google `common-crawlers.json`                                |
| `special-crawlers`        | Google `special-crawlers.json` (AdsBot, Mediapartners, ...) |
| `user-triggered-fetchers` | Google `user-triggered-fetchers.json`, `-google.json`, and `user-triggered-agents.json` |
| `bingbot`                 | `www.bing.com/toolbox/bingbot.json`                          |
| `gptbot`, `oai_searchbot`, `chatgpt_user` | `openai.com/{gptbot,searchbot,chatgpt-user}.json` |
| `claudebot`               | `claude.com/crawling/bots.json` (ClaudeBot, Claude-User and Claude-SearchBot share it) |
| `applebot`                | `search.developer.apple.com/applebot.json`                   |

CLI usage:

```bash
# Filter a log to verified-crawler-only output
python verify_crawler.py \
  --input access.log \
  --output verified.ndjson \
  --format combined

# Report which crawler families are present without filtering
python verify_crawler.py \
  --input access.log \
  --format combined \
  --summary-only

# Restrict to a specific crawler subset
python verify_crawler.py \
  --input access.log \
  --format combined \
  --crawlers googlebot,bingbot
```

`--format` is autodetected when omitted, as in `parse_logs.py`. The
summary on stderr separates **spoofed** requests (the User-Agent
claims a crawler whose ranges are loaded, and the IP is outside them)
from **unverifiable** ones (the claimed crawler's ranges could not be
loaded, which happens only with `--allow-missing-ranges`). Without
that flag, a list that cannot be loaded exits 2, as do unknown
`--crawlers` names and unreadable input; `--cache-dir` moves the
range cache.

For Googlebot-only workflows, Chapter 16's
[`verify-googlebot.py`](../chapter-16-crawl-budget/verify-googlebot.py)
remains the canonical tool. This script is the right choice for
sites that care about AI crawler activity alongside traditional
search crawlers.

### `crawl_analytics.sql`

The six analytical queries from Chapter 18 sections 18.5 through
18.7, parameterized for use against any standard log table schema.
Each query is annotated with the section it corresponds to and the
question it answers.

The queries assume the enriched schema produced by `enrich_logs.py`
loaded as a table named `enriched_logs`:

| Column               | Type                       | Notes                          |
| -------------------- | -------------------------- | ------------------------------ |
| `timestamp`          | timestamp with timezone    | UTC                            |
| `remote_addr`        | string                     | client IP (may be anonymized)  |
| `uri`                | string                     | full URI with query string     |
| `path`               | string                     | URI with query stripped        |
| `status`             | integer                    | HTTP status code               |
| `bytes_sent`         | integer                    | response body size             |
| `request_time`       | float                      | seconds                        |
| `verified_crawler`   | string                     | lowercased crawler name or `''` |
| `crawler_purpose`    | string                     | `search`, `ai_training`, `ai_search` or `''` |
| `verified_googlebot` | boolean                    | derived                        |

The queries are written in DuckDB SQL. The header of
`crawl_analytics.sql` lists the changes BigQuery, Snowflake,
PostgreSQL and ClickHouse need (date arithmetic, percentiles, array
length). Query 6 also needs a `sitemap_snapshot(path, snapshot_date)`
table and uses its most recent snapshot.

Run a single query with the DuckDB CLI, exposing the Parquet file as
`enriched_logs` first:

```bash
duckdb -cmd "SET TimeZone = 'UTC';
             CREATE VIEW enriched_logs AS FROM read_parquet('enriched.parquet');" \
  -c "$(sed -n '/^-- Query 1,/,/^-- Query 2,/p' crawl_analytics.sql)"
```

Or load all the queries as views and query them interactively in a
notebook.

### `requirements.txt`

Python dependencies: `duckdb` and `numpy` for the enrichment,
`certifi` for the IP-range downloads (python.org builds of Python
on macOS have no usable CA store without it), and `pytest` for the
tests. All pure-Python or pre-built wheels; no compilation required.
Python 3.11 or later.

## Tests

The suite in [`tests/`](tests/) runs offline: IP ranges come from a
pre-seeded cache and a local HTTP server, and the SQL runs on an
in-memory DuckDB. It covers every log format (including lines in
the exact layout the `log-formats/` configs produce), range fetching
and caching, the enrichment end to end, and each analytical query.
One test starts a local Apache `httpd` with
`log-formats/apache-seo.conf` and parses what it writes; it is
skipped where `httpd` is not installed.

```bash
python -m pytest -q        # or, from the repository root:
make test CHAPTER=chapter-18-log-analysis
```

## Wiring into a daily pipeline

The pipeline shape Chapter 18 argues for is enrich-once,
query-many. A daily cron job reads yesterday's raw logs, normalizes
them, enriches with verified crawler identity, and writes Parquet.
All subsequent analysis reads the Parquet.

```bash
#!/usr/bin/env bash
# /etc/cron.daily/seo-log-enrichment
set -euo pipefail

YESTERDAY=$(date -u -d 'yesterday' +%Y-%m-%d)
RAW_DIR=/var/log/cdn/raw
ENRICHED_DIR=/var/log/cdn/enriched

mkdir -p "${ENRICHED_DIR}/${YESTERDAY}"

# 1. Parse and normalize the raw logs (the quoted glob is expanded
#    by parse_logs.py).
python parse_logs.py \
  --format cloudflare \
  --input "${RAW_DIR}/${YESTERDAY}/*.ndjson.gz" \
  --output "${RAW_DIR}/${YESTERDAY}/normalized.ndjson"

# 2. Enrich with verified crawler identity. Exits non-zero, stopping
#    the job, if a crawler's IP ranges cannot be loaded.
python enrich_logs.py \
  --input "${RAW_DIR}/${YESTERDAY}/normalized.ndjson" \
  --output "${ENRICHED_DIR}/${YESTERDAY}/enriched.parquet"

# 3. Run the analytical queries that produce the dashboard data, one
#    CSV per query (each has its own columns). Query 6 also needs a
#    sitemap_snapshot table, so it is left out here.
for q in 1 2 3 4 5; do
  duckdb -csv \
    -cmd "SET TimeZone = 'UTC';
          CREATE VIEW enriched_logs AS
          FROM read_parquet('${ENRICHED_DIR}/${YESTERDAY}/enriched.parquet');" \
    -c "$(sed -n "/^-- Query ${q},/,/^-- Query $((q + 1)),/p" crawl_analytics.sql)" \
    > "${ENRICHED_DIR}/${YESTERDAY}/query-${q}.csv"
done

# 4. Ship the metrics CSVs to your dashboard backend.
for q in 1 2 3 4 5; do
  curl -fsS -X POST "https://metrics.internal/seo?query=${q}" \
    -H 'Content-Type: text/csv' \
    --data-binary "@${ENRICHED_DIR}/${YESTERDAY}/query-${q}.csv"
done

# 5. Delete raw logs after enrichment; keep the enriched Parquet.
rm -rf "${RAW_DIR}/${YESTERDAY}"
```

For sites operating at the cloud-scale tier the chapter describes
in 18.4.3 (BigQuery, Athena, ClickHouse), the same pattern applies:
ingest into the warehouse, enrich at ingestion via a transform
step, and run the analytical queries on the enriched table.

## Primary sources

The scripts and the chapter both reference the same primary
sources. See the top-level [`CITATIONS.md`](../../CITATIONS.md) for
the full list.
