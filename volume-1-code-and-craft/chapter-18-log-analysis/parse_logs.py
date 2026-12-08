#!/usr/bin/env python3
"""
parse_logs.py

Log format converter for SEO log analysis. Reads NCSA Combined,
nginx (default and the chapter's seo_combined), nginx JSON, Apache
(the chapter's seo_combined), AWS ALB, and Cloudflare Logpush formats
and emits a normalized JSON Lines stream.

The normalized schema is the union of fields Chapter 18 references
across its analytical queries: timestamp, remote_addr, method, host,
uri, path, status, bytes_sent, referer, user_agent, request_time.

Bad lines are logged to stderr (the first ten, truncated); the
script continues processing the rest of the input.

Exit status: 0 when at least one line was accepted, 1 when none was,
2 when an input cannot be read.
"""

from __future__ import annotations

import argparse
import contextlib
import glob
import gzip
import io
import json
import re
import sys
from collections.abc import Iterator
from datetime import UTC, datetime
from urllib.parse import urlsplit

# The request line and the quoted header fields may contain escaped
# quotes: Apache writes \" and nginx writes \x22, so a quoted field
# is "anything but a quote or a backslash, or a backslash escape".
_QUOTED = r'"((?:[^"\\]|\\.)*)"'

NCSA_COMBINED_RE = re.compile(
    r'^(?P<remote_addr>\S+)\s+\S+\s+\S+\s+'
    # %t and nginx's [$time_local]/[$time_iso8601] are bracketed;
    # Apache's %{format}t is not.
    r'(?:\[(?P<bracketed_ts>[^\]]+)\]|(?P<bare_ts>\d{4}-\d\d-\d\dT\S+))\s+'
    + _QUOTED.replace('(', '(?P<request>', 1) + r'\s+'
    r'(?P<status>\d{3})\s+(?P<bytes_sent>\S+)'
    r'(?:\s+' + _QUOTED.replace('(', '(?P<referer>', 1)
    + r'\s+' + _QUOTED.replace('(', '(?P<user_agent>', 1) + r')?'
    r'(?:\s+(?P<rest>.*))?$'
)

REQUEST_LINE_RE = re.compile(
    r'^(?P<method>[A-Za-z]+)\s+(?P<uri>\S+)(?:\s+HTTP/[\d.]+)?$'
)

# nginx seo_combined ends with `... $host $scheme "$http_x_forwarded_for"`.
# $upstream_response_time before it can hold several comma-separated
# values, so the host is located from the right.
NGINX_SEO_TAIL_RE = re.compile(r'(?P<host>\S+)\s+https?\s+"[^"]*"\s*$')

NCSA_TIMESTAMP_FORMAT = '%d/%b/%Y:%H:%M:%S %z'

ALB_FIELD_INDEX = {
    'type': 0,
    'timestamp': 1,
    'elb': 2,
    'client_ip_port': 3,
    'target_ip_port': 4,
    'request_processing_time': 5,
    'target_processing_time': 6,
    'response_processing_time': 7,
    'elb_status_code': 8,
    'target_status_code': 9,
    'received_bytes': 10,
    'sent_bytes': 11,
    'request': 12,
    'user_agent': 13,
}

ALB_TYPES = frozenset({'http', 'https', 'h2', 'grpcs', 'ws', 'wss'})

GZIP_MAGIC = b'\x1f\x8b'


class InputError(Exception):
    """An input path is missing or unreadable."""


@contextlib.contextmanager
def open_input(path: str) -> Iterator[io.TextIOBase]:
    """Open a log file (or '-' for stdin) as text, gunzipping when
    the content starts with the gzip magic bytes, whatever its name."""
    if path == '-':
        raw = sys.stdin.buffer
        owned = False
    else:
        raw = open(path, 'rb')  # noqa: SIM115, closed in finally
        owned = True
    try:
        buffered = raw if hasattr(raw, 'peek') else io.BufferedReader(raw)
        stream = (gzip.GzipFile(fileobj=buffered)
                  if buffered.peek(2)[:2] == GZIP_MAGIC else buffered)
        text = io.TextIOWrapper(stream, encoding='utf-8', errors='replace',
                                newline='')
        try:
            yield text
        finally:
            text.detach()
    finally:
        if owned:
            raw.close()


def expand_inputs(pattern: str) -> list[str]:
    """Expand a path or glob into the files to read, in sorted order."""
    if pattern == '-':
        return ['-']
    if glob.has_magic(pattern):
        paths = sorted(glob.glob(pattern))
        if not paths:
            raise InputError(f'no files match {pattern}')
        return paths
    try:
        with open(pattern, 'rb'):
            pass
    except OSError as exc:
        raise InputError(f'cannot read {pattern}: {exc.strerror}') from exc
    return [pattern]


def normalize_timestamp(raw: str) -> str:
    """Return an ISO 8601 UTC timestamp for an NCSA ([10/Oct/2026:13:55:36
    +0000]) or ISO 8601 timestamp; naive times are taken as UTC."""
    raw = raw.strip()
    if raw[:2].isdigit() and raw[2:3] == '/':
        dt = datetime.strptime(raw, NCSA_TIMESTAMP_FORMAT)
    else:
        dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).isoformat()


def extract_path(uri: str) -> str:
    return uri.split('?', 1)[0]


def _unescape(value: str) -> str:
    """Undo Apache (\\") and nginx (\\xHH) log escaping."""
    if '\\' not in value:
        return value
    raw = re.sub(
        rb'\\x([0-9A-Fa-f]{2})|\\(.)',
        lambda m: bytes([int(m[1], 16)]) if m[1] else m[2],
        value.encode('utf-8'),
    )
    return raw.decode('utf-8', errors='replace')


def _dash_to_empty(value: str | None) -> str:
    return '' if value in (None, '-') else value


def _to_float(value) -> float | None:
    if value is None or value == '' or value == '-':
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_int(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _combined_parser(variant: str):
    """Build a parser for the Combined family.

    combined: request time (seconds) if present after the User-Agent.
    nginx:    the chapter's seo_combined, $request_time in seconds and
              $host near the end; plain nginx combined also parses.
    apache:   the chapter's seo_combined, %D in microseconds, then
              %{Host}i.
    """
    def parse(line: str) -> dict | None:
        match = NCSA_COMBINED_RE.match(line.strip())
        if not match:
            return None
        request = REQUEST_LINE_RE.match(_unescape(match['request']))
        if not request:
            return None
        rest = match['rest'] or ''
        tokens = rest.split()
        request_time = _to_float(tokens[0]) if tokens else None
        host = ''
        if variant == 'apache':
            if request_time is not None:
                request_time /= 1_000_000
            if len(tokens) > 1:
                host = _dash_to_empty(tokens[1])
        elif variant == 'nginx':
            tail = NGINX_SEO_TAIL_RE.search(rest)
            if tail:
                host = _dash_to_empty(tail['host'])
        uri = request['uri']
        try:
            timestamp = normalize_timestamp(match['bracketed_ts']
                                            or match['bare_ts'])
        except ValueError:
            return None
        return {
            'timestamp': timestamp,
            'remote_addr': match['remote_addr'],
            'method': request['method'],
            'host': host,
            'uri': uri,
            'path': extract_path(uri),
            'status': int(match['status']),
            'bytes_sent': _to_int(match['bytes_sent']),
            'referer': _dash_to_empty(_unescape(match['referer'] or '')),
            'user_agent': _dash_to_empty(_unescape(match['user_agent'] or '')),
            'request_time': request_time,
        }

    return parse


parse_combined = _combined_parser('combined')
parse_nginx = _combined_parser('nginx')
parse_apache = _combined_parser('apache')


def parse_nginx_json(line: str) -> dict | None:
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict):
        return None

    try:
        uri = record.get('uri') or record.get('request_uri') or ''
        return {
            'timestamp': normalize_timestamp(record['timestamp']),
            'remote_addr': record.get('remote_addr', ''),
            'method': record.get('method', ''),
            'host': record.get('host', ''),
            'uri': uri,
            'path': extract_path(uri),
            'status': _to_int(record.get('status')),
            'bytes_sent': _to_int(record.get('bytes_sent')),
            'referer': _dash_to_empty(record.get('referer')),
            'user_agent': _dash_to_empty(record.get('user_agent')),
            'request_time': _to_float(record.get('request_time')),
        }
    except (TypeError, ValueError, KeyError):
        return None


def _cloudflare_time(value) -> datetime | None:
    """Logpush timestamps are unixnano by default, or unix seconds or
    RFC 3339 depending on the job's timestamp_format; also accept
    milliseconds and microseconds, telling them apart by magnitude."""
    if value is None or value == '':
        return None
    if isinstance(value, (int, float)):
        magnitude = abs(value)
        divisor = (1e9 if magnitude >= 1e17 else
                   1e6 if magnitude >= 1e14 else
                   1e3 if magnitude >= 1e11 else 1)
        return datetime.fromtimestamp(value / divisor, tz=UTC)
    dt = datetime.fromisoformat(str(value))
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def parse_cloudflare(line: str) -> dict | None:
    """Cloudflare Logpush HTTP request format."""
    try:
        record = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(record, dict):
        return None

    try:
        start = _cloudflare_time(record.get('EdgeStartTimestamp')
                                 or record.get('datetime')
                                 or record.get('timestamp'))
        if start is None:
            return None
        end = _cloudflare_time(record.get('EdgeEndTimestamp'))
        request_time = ((end - start).total_seconds()
                        if end is not None and end >= start else None)

        uri = (record.get('ClientRequestURI')
               or record.get('clientrequesturi', ''))
        return {
            'timestamp': start.astimezone(UTC).isoformat(),
            'remote_addr': (record.get('ClientIP')
                            or record.get('clientip', '')),
            'method': (record.get('ClientRequestMethod')
                       or record.get('clientrequesthttpmethodname', '')),
            'host': (record.get('ClientRequestHost')
                     or record.get('clientrequesthost', '')),
            'uri': uri,
            'path': extract_path(uri),
            'status': _to_int(record.get('EdgeResponseStatus')
                              or record.get('edgeresponsestatus')),
            'bytes_sent': _to_int(record.get('EdgeResponseBytes')
                                  or record.get('bytes')),
            'referer': (record.get('ClientRequestReferer')
                        or record.get('referer', '')),
            'user_agent': (record.get('ClientRequestUserAgent')
                           or record.get('useragent', '')),
            'request_time': request_time,
        }
    except (TypeError, ValueError, OverflowError, OSError):
        return None


def _split_alb(line: str) -> list[str]:
    """Split an ALB log line on spaces, keeping quoted fields whole."""
    tokens = []
    current: list[str] = []
    in_quote = False
    for ch in line.strip():
        if ch == '"':
            in_quote = not in_quote
            continue
        if ch == ' ' and not in_quote:
            tokens.append(''.join(current))
            current = []
            continue
        current.append(ch)
    tokens.append(''.join(current))
    return tokens


def parse_alb(line: str) -> dict | None:
    """AWS Application Load Balancer access log format."""
    tokens = _split_alb(line)
    idx = ALB_FIELD_INDEX
    if len(tokens) <= idx['user_agent']:
        return None

    try:
        client = tokens[idx['client_ip_port']]
        client_ip = client.rsplit(':', 1)[0] if ':' in client else client
        client_ip = client_ip.strip('[]')

        request = REQUEST_LINE_RE.match(tokens[idx['request']])
        if not request:
            return None
        # ALB logs the absolute URL: https://host:443/path?query.
        target = urlsplit(request['uri'])
        if target.scheme:
            host = target.hostname or ''
            uri = (target.path or '/') + (f'?{target.query}'
                                          if target.query else '')
        else:
            host, uri = '', request['uri']

        timings = [_to_float(tokens[idx[name]]) for name in (
            'request_processing_time', 'target_processing_time',
            'response_processing_time')]
        # -1 means the ALB could not dispatch or the target closed the
        # connection; the total is unknown then.
        request_time = (round(sum(timings), 6)
                        if all(t is not None and t >= 0 for t in timings)
                        else None)

        return {
            'timestamp': normalize_timestamp(tokens[idx['timestamp']]),
            'remote_addr': client_ip,
            'method': request['method'],
            'host': host,
            'uri': uri,
            'path': extract_path(uri),
            'status': _to_int(tokens[idx['elb_status_code']]),
            'bytes_sent': _to_int(tokens[idx['sent_bytes']]),
            'referer': '',
            'user_agent': _dash_to_empty(tokens[idx['user_agent']]),
            'request_time': request_time,
        }
    except (ValueError, IndexError):
        return None


PARSERS = {
    'combined': parse_combined,
    'apache': parse_apache,
    'nginx': parse_nginx,
    'nginx_json': parse_nginx_json,
    'cloudflare': parse_cloudflare,
    'alb': parse_alb,
}


def detect_format(sample_line: str) -> str:
    """Guess the format from one line. Apache's %D (microseconds)
    cannot be told apart from a seconds field, so Apache logs need
    an explicit --format apache."""
    stripped = sample_line.strip()
    if stripped.startswith('{'):
        try:
            record = json.loads(stripped)
        except json.JSONDecodeError:
            return 'combined'
        if isinstance(record, dict) and (
                'EdgeStartTimestamp' in record or 'ClientIP' in record):
            return 'cloudflare'
        return 'nginx_json'
    tokens = stripped.split(' ', 3)
    if (len(tokens) == 4 and tokens[0] in ALB_TYPES
            and tokens[2].startswith('app/')):
        return 'alb'
    match = NCSA_COMBINED_RE.match(stripped)
    if match and match['rest'] and NGINX_SEO_TAIL_RE.search(match['rest']):
        return 'nginx'
    return 'combined'


def _iter_lines(paths: list[str]) -> Iterator[str]:
    for path in paths:
        with open_input(path) as f:
            yield from f


def process(input_pattern: str, output_path: str | None,
            fmt: str | None) -> dict:
    """Parse every input matching input_pattern and write JSON Lines.
    Raises InputError when an input cannot be read."""
    paths = expand_inputs(input_pattern)
    stats = {'accepted': 0, 'rejected': 0}
    parser = PARSERS.get(fmt) if fmt else None
    if fmt and parser is None:
        raise ValueError(f'unknown format: {fmt}')

    with contextlib.ExitStack() as stack:
        output_handle = (stack.enter_context(
            open(output_path, 'w', encoding='utf-8'))
            if output_path else sys.stdout)
        try:
            for line in _iter_lines(paths):
                if not line.strip():
                    continue
                if parser is None:
                    fmt = detect_format(line)
                    parser = PARSERS[fmt]
                    sys.stderr.write(f'autodetected format: {fmt}\n')
                record = parser(line)
                if record:
                    output_handle.write(json.dumps(record) + '\n')
                    stats['accepted'] += 1
                else:
                    stats['rejected'] += 1
                    if stats['rejected'] <= 10:
                        sys.stderr.write(f'bad line: {line.rstrip()[:200]}\n')
        except (OSError, EOFError) as exc:
            raise InputError(f'cannot read input: {exc}') from exc

    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--input', required=True,
                        help='Input log file or quoted glob; gzip is '
                             'detected from the content; - for stdin')
    parser.add_argument('--output', help='Output path, stdout if omitted')
    parser.add_argument('--format', choices=sorted(PARSERS.keys()),
                        help='Input format, autodetected if omitted '
                             '(Apache seo_combined needs --format apache)')
    args = parser.parse_args(argv)

    try:
        stats = process(args.input, args.output, args.format)
    except InputError as exc:
        sys.stderr.write(f'error: {exc}\n')
        return 2

    sys.stderr.write('\nparse summary\n')
    sys.stderr.write('-' * 40 + '\n')
    sys.stderr.write(f'accepted: {stats["accepted"]}\n')
    sys.stderr.write(f'rejected: {stats["rejected"]}\n')

    return 0 if stats['accepted'] > 0 else 1


if __name__ == '__main__':
    sys.exit(main())
