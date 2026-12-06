#!/usr/bin/env python3
"""
crawl-waste-analyzer.py

Consume a verified Googlebot log (typically the output of
verify-googlebot.py) and produce the standard crawl-waste diagnostic
report from Chapter 16 of SEO for Engineers, Volume 1.

The script materializes in code what the chapter's three awk queries
describe in shell, plus four further analyses the chapter calls out
as worth tracking on every run:

  1. Status code distribution (200 / 304 / 404 / 410 / 3xx / 5xx).
  2. Top URL patterns by crawl volume, query strings stripped.
  3. Parameter frequency across all crawled URLs.
  4. Asset-path crawl share (CSS, JS, image, framework chunks).
  5. Soft-404 candidates (200 with response size below threshold).
  6. Redirect-chain ratio (per-pattern 3xx / total).
  7. Per-URL-pattern TTFB p50 and p95 (if response times are present).

Output is JSON. A human-readable summary is also written to stderr.
The script makes no policy recommendations; it produces the data the
chapter's decision framework operates on.

Exit codes: 0 the report was written, 2 usage error or unreadable log.
"""

import argparse
import gzip
import json
import math
import re
import sys
import urllib.parse
from collections import Counter, defaultdict
from dataclasses import dataclass, field

DEFAULT_SOFT_404_THRESHOLD = 1024
DEFAULT_TOP_PATTERNS = 50
DEFAULT_TOP_PARAMETERS = 50
MAX_SOFT_404_REPORTED = 200

ASSET_PATH_RE = re.compile(
    r'\.(?:css|js|mjs|map|png|jpe?g|gif|svg|webp|avif|ico|woff2?|ttf|otf|eot)'
    r'(?:[?#]|$)',
    re.IGNORECASE,
)
ASSET_DIR_RE = re.compile(
    r'^/(?:static|assets|_next|_nuxt|build|dist|public|cdn)/',
    re.IGNORECASE,
)

# A double-quoted log field; Apache escapes a quote inside it as \".
QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
FIELD_RE = re.compile(r'\S+')
REQUEST_RE = re.compile(r'^([A-Z]+) (\S+)(?: HTTP/[0-9.]+)?$')


@dataclass
class PatternStats:
    requests: int = 0
    bytes_total: int = 0
    status_counts: Counter = field(default_factory=Counter)
    response_times: list = field(default_factory=list)


@dataclass
class Hit:
    status: int
    url: str
    size: int | None
    rtime: float | None
    method: str | None = None


def open_log(path):
    with open(path, 'rb') as f:
        magic = f.read(2)
    if magic == b'\x1f\x8b':
        return gzip.open(path, 'rt', encoding='utf-8', errors='replace')
    return open(path, encoding='utf-8', errors='replace')


def log_field(line, index):
    """Return a field of a log line by 1-indexed whitespace position,
    counted from the end when negative. A field that opens a quoted
    string runs to the closing quote. None if there is no such field."""
    matches = list(FIELD_RE.finditer(line))
    try:
        m = matches[index - 1 if index > 0 else index]
    except IndexError:
        return None
    if line[m.start()] == '"':
        quoted = QUOTED_RE.match(line, m.start())
        if quoted:
            return quoted.group(1)
    return m.group()


def parse_line(line, status_field, url_field, size_field, rtime_field):
    """
    Extract a Hit (status, url, size, response_time, method) from a log
    line, or None if the line has no status or URL.

    Defaults assume NCSA combined log format with response time
    appended:
      $remote_addr - - [$time_local] "$request" $status $body_bytes
      "$referrer" "$user_agent" $request_time

    Fields are numbered by whitespace position, so in that format the
    status is field 9 and the size field 10. The response time follows
    a User-Agent of varying length, so address it from the end (-1).
    The URL is taken from the quoted request string ("METHOD URL
    HTTP/1.1"), falling back to url_field.
    """
    method = url = None
    for q in QUOTED_RE.findall(line):
        m = REQUEST_RE.match(q)
        if m:
            method, url = m.groups()
            break
    if url is None and url_field is not None:
        url = log_field(line, url_field)
    if not url:
        return None

    try:
        status = int(log_field(line, status_field))
    except (TypeError, ValueError):
        return None

    # '-' is how the common log format writes a zero-byte body.
    raw_size = log_field(line, size_field)
    if raw_size == '-':
        size = 0
    else:
        try:
            size = int(raw_size)
        except (TypeError, ValueError):
            size = None

    rtime = None
    if rtime_field is not None:
        try:
            rtime = float(log_field(line, rtime_field))
        except (TypeError, ValueError):
            rtime = None

    return Hit(status, url, size, rtime, method)


def _split_target(url):
    """(path, query) of a request target. An origin-form target such as
    //products/x is a path: urlsplit would read 'products' as a host."""
    if url.startswith('/'):
        rest = url.split('#', 1)[0]
        path, _, query = rest.partition('?')
        return path, query
    parsed = urllib.parse.urlsplit(url)
    return parsed.path, parsed.query


def url_pattern(url):
    """
    Strip query string and fragment for pattern aggregation. Leaves
    the path alone; faceted-aggregation (per-segment templating) is
    Chapter 17's concern, not chapter 16's.
    """
    return _split_target(url)[0] or '/'


def parameters(url):
    query = _split_target(url)[1]
    if not query:
        return []
    return [name for name, _ in urllib.parse.parse_qsl(
        query, keep_blank_values=True
    )]


def is_asset(url):
    path = url_pattern(url)
    return bool(ASSET_PATH_RE.search(path) or ASSET_DIR_RE.match(path))


def status_bucket(status):
    if status == 200:
        return '200'
    if status == 304:
        return '304'
    if status == 404:
        return '404'
    if status == 410:
        return '410'
    if 300 <= status < 400:
        return '3xx'
    if 500 <= status < 600:
        return '5xx'
    if 200 <= status < 300:
        return '2xx_other'
    if 400 <= status < 500:
        return '4xx_other'
    return 'other'


def percentile(values, p):
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * (p / 100)
    f = math.floor(k)
    c = math.ceil(k)
    if f == c:
        return ordered[int(k)]
    return ordered[f] + (ordered[c] - ordered[f]) * (k - f)


def analyze(args):
    """Build the report. Raises OSError/EOFError if the log is unreadable."""
    status_counter = Counter()
    pattern_stats: dict[str, PatternStats] = defaultdict(PatternStats)
    parameter_counter = Counter()
    # url -> {'url', 'size' (smallest seen), 'hits'}
    soft_404_candidates = {}
    all_response_times = []
    asset_requests = 0
    total_requests = 0
    unparseable = 0

    with open_log(args.log) as f:
        for line in f:
            hit = parse_line(
                line, args.status_field, args.url_field,
                args.size_field, args.rtime_field,
            )
            if hit is None:
                unparseable += 1
                continue
            total_requests += 1

            bucket = status_bucket(hit.status)
            status_counter[bucket] += 1

            pattern = url_pattern(hit.url)
            stats = pattern_stats[pattern]
            stats.requests += 1
            stats.bytes_total += hit.size or 0
            stats.status_counts[bucket] += 1
            if hit.rtime is not None:
                stats.response_times.append(hit.rtime)
                all_response_times.append(hit.rtime)

            for param in parameters(hit.url):
                parameter_counter[param] += 1

            if is_asset(hit.url):
                asset_requests += 1

            # A HEAD response has no body, so its size says nothing.
            if (
                hit.status == 200
                and hit.method != 'HEAD'
                and hit.size is not None
                and hit.size < args.soft_404_threshold
            ):
                entry = soft_404_candidates.setdefault(
                    hit.url, {'url': hit.url, 'size': hit.size, 'hits': 0},
                )
                entry['size'] = min(entry['size'], hit.size)
                entry['hits'] += 1

    top_patterns = sorted(
        pattern_stats.items(), key=lambda kv: kv[1].requests, reverse=True,
    )[: args.top_patterns]

    top_pattern_report = []
    for pattern, stats in top_patterns:
        entry = {
            'pattern': pattern,
            'requests': stats.requests,
            'share': stats.requests / total_requests if total_requests else 0,
            'status_breakdown': dict(stats.status_counts),
            'redirect_ratio': (
                (stats.status_counts.get('3xx', 0) / stats.requests)
                if stats.requests else 0
            ),
        }
        if stats.response_times:
            entry['ttfb_p50'] = percentile(stats.response_times, 50)
            entry['ttfb_p95'] = percentile(stats.response_times, 95)
        top_pattern_report.append(entry)

    top_parameter_report = [
        {'parameter': p, 'count': c}
        for p, c in parameter_counter.most_common(args.top_parameters)
    ]

    soft_404_report = sorted(
        soft_404_candidates.values(), key=lambda x: (x['size'], -x['hits'], x['url']),
    )[:MAX_SOFT_404_REPORTED]

    report = {
        'totals': {
            'requests': total_requests,
            'unparseable': unparseable,
            'soft_404_candidate_urls': len(soft_404_candidates),
        },
        'status_distribution': {
            bucket: {
                'count': count,
                'share': count / total_requests if total_requests else 0,
            }
            for bucket, count in status_counter.most_common()
        },
        'asset_share': {
            'requests': asset_requests,
            'share': asset_requests / total_requests if total_requests else 0,
        },
        'top_patterns': top_pattern_report,
        'top_parameters': top_parameter_report,
        'soft_404_candidates': soft_404_report,
    }
    if all_response_times:
        report['ttfb_site'] = {
            'p50': percentile(all_response_times, 50),
            'p95': percentile(all_response_times, 95),
        }

    return report


def write_summary(report, stream):
    totals = report['totals']
    stream.write('\ncrawl-waste summary\n')
    stream.write('-' * 60 + '\n')
    stream.write(f'total requests:    {totals["requests"]:>10}\n')
    stream.write(f'unparseable lines: {totals["unparseable"]:>10}\n')
    if totals['requests'] == 0 and totals['unparseable']:
        stream.write(
            'warning: no line could be parsed; check --status-field and '
            '--size-field against your log format\n'
        )

    stream.write('\nstatus distribution\n')
    for bucket, info in report['status_distribution'].items():
        stream.write(
            f'  {bucket:>10}  {info["count"]:>10}  {info["share"] * 100:>6.2f}%\n'
        )

    asset = report['asset_share']
    stream.write(
        f'\nasset share:       {asset["requests"]:>10}  '
        f'{asset["share"] * 100:>6.2f}%\n'
    )

    if 'ttfb_site' in report:
        site = report['ttfb_site']
        stream.write(f'site response time: p50={site["p50"]:.3f}  p95={site["p95"]:.3f}\n')

    stream.write('\ntop 10 URL patterns by crawl volume\n')
    for entry in report['top_patterns'][:10]:
        line = (
            f'  {entry["requests"]:>8}  '
            f'{entry["share"] * 100:>5.2f}%  '
            f'redir={entry["redirect_ratio"] * 100:>5.1f}%  '
            f'{entry["pattern"]}\n'
        )
        stream.write(line)

    stream.write('\ntop 10 parameters\n')
    for entry in report['top_parameters'][:10]:
        stream.write(f'  {entry["count"]:>8}  {entry["parameter"]}\n')

    stream.write(f'\nsoft-404 candidate URLs: {totals["soft_404_candidate_urls"]}\n')


def field_index(value):
    try:
        index = int(value)
    except ValueError:
        index = 0
    if index == 0:
        raise argparse.ArgumentTypeError(
            f'expected a 1-indexed field number, or negative to count from the end: {value!r}'
        )
    return index


def non_negative_int(value):
    try:
        number = int(value)
    except ValueError:
        number = -1
    if number < 0:
        raise argparse.ArgumentTypeError(f'expected a whole number >= 0: {value!r}')
    return number


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('--log', required=True,
                        help='Path to verified Googlebot log (plain or gzip)')
    parser.add_argument('--output',
                        help='Write JSON report to this file (default stdout)')
    parser.add_argument('--top-patterns', type=non_negative_int,
                        default=DEFAULT_TOP_PATTERNS,
                        help='Number of URL patterns to report')
    parser.add_argument('--top-parameters', type=non_negative_int,
                        default=DEFAULT_TOP_PARAMETERS,
                        help='Number of URL parameters to report')
    parser.add_argument('--soft-404-threshold', type=non_negative_int,
                        default=DEFAULT_SOFT_404_THRESHOLD,
                        help='Body-size threshold (bytes) for soft-404 flagging')
    parser.add_argument('--status-field', type=field_index, default=9,
                        help='1-indexed whitespace field containing the HTTP '
                             'status code (default 9)')
    parser.add_argument('--url-field', type=field_index, default=7,
                        help='1-indexed field containing the URL (fallback '
                             'if no quoted request line is found)')
    parser.add_argument('--size-field', type=field_index, default=10,
                        help='1-indexed field containing the response size (default 10)')
    parser.add_argument('--rtime-field', type=field_index, default=None,
                        help='Field containing the response time; negative '
                             'counts from the end (-1 is the last field). '
                             'If unset, TTFB percentiles are omitted.')
    args = parser.parse_args(argv)

    try:
        report = analyze(args)
    except (OSError, EOFError) as e:
        print(f'error: cannot read {args.log}: {e}', file=sys.stderr)
        return 2

    if args.output:
        try:
            with open(args.output, 'w', encoding='utf-8') as f:
                json.dump(report, f, indent=2)
        except OSError as e:
            print(f'error: cannot write {args.output}: {e}', file=sys.stderr)
            return 2
    else:
        json.dump(report, sys.stdout, indent=2)
        sys.stdout.write('\n')

    write_summary(report, sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
