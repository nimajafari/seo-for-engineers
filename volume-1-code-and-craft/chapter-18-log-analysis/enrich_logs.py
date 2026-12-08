#!/usr/bin/env python3
"""
enrich_logs.py

The DuckDB enrichment pipeline from Chapter 18 section 18.4.2,
productized. Reads normalized JSON Lines (the output of
parse_logs.py), verifies crawler identity by IP against published
IP ranges, extracts the path from the URI, anonymizes IPs after
verification, and writes ZSTD-compressed Parquet.

The enrich-once-query-many pattern the chapter argues for.

Exit status: 0 on success, 2 on a usage error, unreadable input, or
IP ranges that could not be loaded (unless --allow-missing-ranges).
"""

from __future__ import annotations

import argparse
import ipaddress
import sys
from pathlib import Path

import duckdb

import verify_crawler as VC

# Column types for read_json. Declaring them (instead of letting
# DuckDB infer them) keeps the Parquet schema stable: a day whose
# request_time is all null still gets a DOUBLE column, and the
# timestamp is parsed with its UTC offset.
INPUT_COLUMNS = {
    'timestamp': 'TIMESTAMPTZ',
    'remote_addr': 'VARCHAR',
    'method': 'VARCHAR',
    'host': 'VARCHAR',
    'uri': 'VARCHAR',
    'status': 'INTEGER',
    'bytes_sent': 'BIGINT',
    'referer': 'VARCHAR',
    'user_agent': 'VARCHAR',
    'request_time': 'DOUBLE',
}


def anonymize_ip(ip_str: str) -> str:
    """Zero the last octet of IPv4 or the last 80 bits of IPv6."""
    if not ip_str:
        return ''
    try:
        ip = VC.parse_ip(ip_str)
    except ValueError:
        return ''
    prefix = 24 if ip.version == 4 else 48
    return str(ipaddress.ip_network(f'{ip}/{prefix}', strict=False)
               .network_address)


def build_verifier(crawler_filter: list | None,
                   cache_dir: Path | None = None,
                   strict: bool = True):
    crawlers = VC.load_all_crawlers(crawler_filter, cache_dir=cache_dir,
                                    strict=strict)
    classify = VC.make_classifier(crawlers)
    purpose_lookup = {name: c.purpose for name, c in crawlers.items()}

    def verify(ip_str: str) -> str:
        return (classify(ip_str) or '') if ip_str else ''

    def purpose(crawler: str) -> str:
        return purpose_lookup.get(crawler, '')

    return verify, purpose


def _sql_quote(value: str) -> str:
    """SQL string-literal escape for paths that we have to embed
    directly into COPY ... TO and read_json(), neither of which
    accepts parameter binding."""
    return value.replace("'", "''")


def enrich(input_glob: str, output_path: str,
           crawler_filter: list | None,
           anonymize: bool,
           cache_dir: Path | None = None,
           strict: bool = True) -> None:
    verify, purpose = build_verifier(crawler_filter, cache_dir, strict)

    con = duckdb.connect(':memory:')
    # Timestamps are stored as UTC wall-clock time. Without this,
    # TIMESTAMPTZ -> TIMESTAMP converts to the machine's time zone.
    con.execute("SET TimeZone = 'UTC'")
    con.create_function('verify_crawler', verify, ['VARCHAR'], 'VARCHAR')
    con.create_function('crawler_purpose', purpose, ['VARCHAR'], 'VARCHAR')

    if anonymize:
        con.create_function('anonymize_ip', anonymize_ip,
                            ['VARCHAR'], 'VARCHAR')
        ip_expr = 'anonymize_ip(remote_addr)'
    else:
        ip_expr = 'remote_addr'

    sys.stderr.write(f'reading from: {input_glob}\n')
    sys.stderr.write(f'writing to:   {output_path}\n')
    sys.stderr.write(f'anonymize:    {anonymize}\n\n')

    input_sql = _sql_quote(input_glob)
    output_sql = _sql_quote(output_path)
    columns_sql = '{' + ', '.join(
        f"'{name}': '{sql_type}'" for name, sql_type in INPUT_COLUMNS.items()
    ) + '}'

    # CTE so verify_crawler() is invoked once per row instead of
    # three times (once for the column, once for crawler_purpose,
    # once for the verified_googlebot flag). Inside the CTE,
    # remote_addr in verify_crawler() is the raw input column, so
    # verification sees the full address before anonymization.
    con.execute(f"""
        COPY (
            WITH typed AS (
                SELECT
                    CAST(timestamp AS TIMESTAMP) AS timestamp,
                    {ip_expr} AS remote_addr,
                    method,
                    host,
                    uri,
                    regexp_extract(uri, '^([^?]*)', 1) AS path,
                    status,
                    bytes_sent,
                    user_agent,
                    request_time,
                    verify_crawler(remote_addr) AS verified_crawler
                FROM read_json('{input_sql}',
                               format = 'newline_delimited',
                               columns = {columns_sql})
            )
            SELECT
                timestamp,
                remote_addr,
                method,
                host,
                uri,
                path,
                status,
                bytes_sent,
                user_agent,
                request_time,
                verified_crawler,
                crawler_purpose(verified_crawler) AS crawler_purpose,
                verified_crawler IN ('googlebot', 'special-crawlers')
                    AS verified_googlebot
            FROM typed
        )
        TO '{output_sql}' (FORMAT PARQUET, COMPRESSION ZSTD)
    """)

    summary = con.execute(f"""
        SELECT
            COUNT(*) AS total_requests,
            COUNT(*) FILTER (WHERE verified_crawler != '') AS verified_crawlers,
            COUNT(DISTINCT verified_crawler) FILTER
                (WHERE verified_crawler != '') AS distinct_crawler_types
        FROM read_parquet('{output_sql}')
    """).fetchone()

    crawler_breakdown = con.execute(f"""
        SELECT verified_crawler, COUNT(*) AS requests
        FROM read_parquet('{output_sql}')
        WHERE verified_crawler != ''
        GROUP BY verified_crawler
        ORDER BY requests DESC
    """).fetchall()

    sys.stderr.write('enrichment summary\n')
    sys.stderr.write('-' * 50 + '\n')
    sys.stderr.write(f'total requests:        {summary[0]}\n')
    sys.stderr.write(f'verified crawlers:     {summary[1]}\n')
    sys.stderr.write(f'distinct crawler types: {summary[2]}\n')
    if crawler_breakdown:
        sys.stderr.write('\nby crawler:\n')
        for crawler, count in crawler_breakdown:
            sys.stderr.write(f'  {crawler:25s} {count:>10}\n')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--input', required=True,
                        help='Input path or glob, e.g. '
                             "'logs/raw/access-*.ndjson.gz'")
    parser.add_argument('--output', required=True,
                        help='Output Parquet file path')
    parser.add_argument('--crawlers',
                        help='Comma-separated subset of: '
                             + ', '.join(VC.CRAWLER_NAMES))
    parser.add_argument('--no-anonymize', action='store_true',
                        help='Keep full IP addresses (default: anonymize)')
    parser.add_argument('--cache-dir', type=Path, default=VC.CACHE_DIR,
                        help='IP-range cache directory '
                             f'(default {VC.CACHE_DIR})')
    parser.add_argument('--allow-missing-ranges', action='store_true',
                        help='Warn instead of failing when a range list '
                             'cannot be loaded')
    args = parser.parse_args(argv)

    crawler_filter: list | None = (
        args.crawlers.split(',') if args.crawlers else None
    )

    try:
        enrich(args.input, args.output, crawler_filter,
               anonymize=not args.no_anonymize,
               cache_dir=args.cache_dir,
               strict=not args.allow_missing_ranges)
    except (ValueError, VC.RangesUnavailable, duckdb.Error) as exc:
        sys.stderr.write(f'error: {exc}\n')
        return 2
    return 0


if __name__ == '__main__':
    sys.exit(main())
