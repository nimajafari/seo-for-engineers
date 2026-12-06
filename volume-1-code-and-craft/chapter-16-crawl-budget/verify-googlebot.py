#!/usr/bin/env python3
"""
verify-googlebot.py

Filter a server access log to verified Googlebot requests. A request
is accepted only if the User-Agent contains a known Google crawler
product token and the source IP falls within the IP range list
Google publishes for that crawler:

  common-crawlers                 Googlebot, Googlebot-Image/-Video,
                                  GoogleOther
  special-crawlers                AdsBot-Google, Mediapartners-Google,
                                  Storebot-Google
  user-triggered-fetchers-google  APIs-Google, FeedFetcher-Google,
                                  Google-Read-Aloud

The lists are fetched from developers.google.com and cached locally
for 24 hours. If a refresh fails, a stale cached copy is used with a
warning. Forward and reverse DNS verification (the alternative method
documented by Google) is slower and not implemented here; the IP-range
method is preferred for bulk log processing.

Output is the subset of input lines that pass verification. A summary
of accepted and rejected requests is written to stderr.

Exit codes: 0 the log was processed, 2 usage error, unreadable log, or
a range list that could not be fetched and was not cached.
"""

import argparse
import contextlib
import gzip
import ipaddress
import json
import os
import re
import ssl
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from dataclasses import dataclass

RANGES_BASE_URL = 'https://developers.google.com/static/crawling/ipranges/'
# The old search/apis/ipranges/googlebot.json URL redirects to
# common-crawlers.json.
RANGE_LISTS = {
    name: f'{RANGES_BASE_URL}{name}.json'
    for name in (
        'common-crawlers',
        'special-crawlers',
        'user-triggered-fetchers-google',
    )
}
DEFAULT_CACHE_DIR = os.path.expanduser('~/.cache/googlebot-ranges')
CACHE_TTL_SECONDS = 24 * 60 * 60
USER_AGENT = 'VerifyGooglebot/2.0 (+chapter-16-tooling)'

# Product token -> the range list Google publishes its IPs in. Do not
# add user-triggered-fetchers.json: those IPs run code that Google
# users control (App Engine, Apps Script), so anyone can send any
# User-Agent from them.
CRAWLER_TOKENS = {
    'Googlebot': 'common-crawlers',
    'Googlebot-Image': 'common-crawlers',
    'Googlebot-News': 'common-crawlers',
    'Googlebot-Video': 'common-crawlers',
    'GoogleOther': 'common-crawlers',
    'GoogleOther-Image': 'common-crawlers',
    'GoogleOther-Video': 'common-crawlers',
    'Storebot-Google': 'special-crawlers',
    'AdsBot-Google': 'special-crawlers',
    'AdsBot-Google-Mobile': 'special-crawlers',
    'Mediapartners-Google': 'special-crawlers',
    'APIs-Google': 'user-triggered-fetchers-google',
    'FeedFetcher-Google': 'user-triggered-fetchers-google',
    'Google-Read-Aloud': 'user-triggered-fetchers-google',
}
GOOGLEBOT_TOKENS = tuple(CRAWLER_TOKENS)
STRICT_GOOGLEBOT_TOKENS = ('Googlebot',)

# A token matches only as a whole product token: "Googlebot" must not
# match inside "Googlebot-Image" or "NotGooglebot".
_TOKEN_RES = {
    token: re.compile(
        r'(?<![A-Za-z0-9_-])' + re.escape(token) + r'(?![A-Za-z0-9_-])',
        re.IGNORECASE,
    )
    for token in CRAWLER_TOKENS
}

# A double-quoted log field; Apache escapes a quote inside it as \".
QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"')
FIELD_RE = re.compile(r'\S+')


class RangesError(Exception):
    pass


@dataclass
class Stats:
    accepted: int = 0
    rejected_ip: int = 0
    rejected_ua: int = 0
    rejected_both: int = 0
    unparseable: int = 0

    @property
    def total(self):
        return (
            self.accepted
            + self.rejected_ip
            + self.rejected_ua
            + self.rejected_both
            + self.unparseable
        )


def ssl_context():
    """Use certifi's CA bundle when it is installed: the python.org
    macOS builds ship without a trust store."""
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def fetch_json(url):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=15, context=ssl_context()) as response:
        return json.load(response)


def parse_ranges(data):
    if not isinstance(data, dict) or not isinstance(data.get('prefixes'), list):
        raise ValueError('no "prefixes" list')
    networks = []
    for prefix in data['prefixes']:
        cidr = prefix.get('ipv4Prefix') or prefix.get('ipv6Prefix')
        if cidr:
            networks.append(ipaddress.ip_network(cidr))
    return networks


def _read_cache(path):
    try:
        with open(path, encoding='utf-8') as f:
            return parse_ranges(json.load(f))
    except (OSError, ValueError, TypeError):
        return None


def _write_cache(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def load_range_list(name, cache_dir, refresh=False):
    path = os.path.join(cache_dir, f'{name}.json')
    cached = _read_cache(path)
    if cached is not None and not refresh:
        age = time.time() - os.path.getmtime(path)
        if age < CACHE_TTL_SECONDS:
            return cached

    url = RANGE_LISTS[name]
    sys.stderr.write(f'fetching Google IP ranges from {url}\n')
    try:
        data = fetch_json(url)
        networks = parse_ranges(data)
    except Exception as e:  # network, HTTP, JSON or schema failure
        if cached is not None:
            sys.stderr.write(
                f'warning: could not refresh {name} ({e}); using the cached copy\n'
            )
            return cached
        raise RangesError(f'could not fetch {url}: {e}') from e
    _write_cache(path, data)
    return networks


def load_ranges(tokens, cache_dir, refresh=False):
    """Return {list name: networks} for the lists the tokens need."""
    names = sorted({CRAWLER_TOKENS[t] for t in tokens})
    return {name: load_range_list(name, cache_dir, refresh) for name in names}


def parse_ip(value):
    """Parse a logged client IP; None if it is not one. IPv4-mapped
    IPv6 (::ffff:66.249.66.1), which dual-stack servers log for IPv4
    clients, is unwrapped so it matches Google's IPv4 prefixes."""
    try:
        ip = ipaddress.ip_address(value.strip('"[]'))
    except ValueError:
        return None
    if ip.version == 6 and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


def ip_in_networks(ip, networks):
    if isinstance(ip, str):
        ip = parse_ip(ip)
    return ip is not None and any(ip in net for net in networks)


def matched_tokens(ua, tokens):
    if not ua:
        return []
    return [t for t in tokens if _TOKEN_RES[t].search(ua)]


def ua_matches_googlebot(ua, tokens):
    return bool(matched_tokens(ua, tokens))


def classify(ip, ua, tokens, ranges):
    """Return 'accepted', 'rejected_ip' (UA claims a Google crawler but
    the IP is not in that crawler's list), 'rejected_ua' (Google crawler
    IP, other UA) or 'rejected_both'."""
    claimed = matched_tokens(ua, tokens)
    if claimed:
        lists = {CRAWLER_TOKENS[t] for t in claimed}
        if any(ip_in_networks(ip, ranges.get(name, ())) for name in lists):
            return 'accepted'
        return 'rejected_ip'
    if any(ip_in_networks(ip, nets) for nets in ranges.values()):
        return 'rejected_ua'
    return 'rejected_both'


def log_field(line, index):
    """Return a field of a log line by 1-indexed whitespace position,
    counted from the end when negative. A field that opens a quoted
    string runs to the closing quote, so a User-Agent with spaces in it
    is returned whole. None if the line has no such field."""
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


def parse_line(line, ip_field, ua_field):
    """Extract (ip, user_agent) from a log line.

    Default behavior is the NCSA combined log format, where the IP
    is the first whitespace-separated token and the User-Agent is
    the last quoted field. Custom formats can pass explicit field
    indexes.
    """
    ip = log_field(line, ip_field)
    if ip is None:
        return None
    if ua_field is None:
        quoted = QUOTED_RE.findall(line)
        if not quoted:
            return None
        ua = quoted[-1]
    else:
        ua = log_field(line, ua_field)
        if ua is None:
            return None
    return ip, ua


def open_log(path):
    with open(path, 'rb') as f:
        magic = f.read(2)
    if magic == b'\x1f\x8b':
        return gzip.open(path, 'rt', encoding='utf-8', errors='replace')
    return open(path, encoding='utf-8', errors='replace')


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


def write_summary(stats, spoofed, stream):
    stream.write('\nverification summary\n')
    stream.write('-' * 60 + '\n')
    stream.write(f'total lines:           {stats.total:>10}\n')
    stream.write(f'accepted (verified):   {stats.accepted:>10}\n')
    stream.write(f'rejected (UA spoofed): {stats.rejected_ip:>10}\n')
    stream.write(f'rejected (wrong UA):   {stats.rejected_ua:>10}\n')
    stream.write(f'rejected (both fail):  {stats.rejected_both:>10}\n')
    stream.write(f'unparseable:           {stats.unparseable:>10}\n')
    if spoofed:
        stream.write(
            '\ntop spoofed-UA examples (UA claims a Google crawler, IP does not match):\n'
        )
        for ua, count in spoofed.most_common(5):
            stream.write(f'  {count:>6}  {ua}\n')


def main(argv=None):
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument('--log', required=True, help='Path to access log (plain or gzip)')
    parser.add_argument('--output', help='Write filtered output to this file (default stdout)')
    parser.add_argument(
        '--cache-dir', default=DEFAULT_CACHE_DIR,
        help=f'Where to cache the IP range lists (default {DEFAULT_CACHE_DIR})',
    )
    parser.add_argument('--refresh-ranges', action='store_true', help='Force refresh of cached IP ranges')
    parser.add_argument(
        '--ip-field', type=field_index, default=1,
        help='1-indexed whitespace field containing the client IP (default 1)',
    )
    parser.add_argument(
        '--ua-field', type=field_index, default=None,
        help='1-indexed whitespace field where the quoted User-Agent starts. '
             'Default: the last quoted field (NCSA combined).',
    )
    parser.add_argument(
        '--strict-googlebot', action='store_true',
        help='Only accept the Googlebot token, not Googlebot-Image or the rest of the family',
    )
    parser.add_argument('--summary-only', action='store_true', help='Suppress filtered log output')
    args = parser.parse_args(argv)

    tokens = STRICT_GOOGLEBOT_TOKENS if args.strict_googlebot else GOOGLEBOT_TOKENS

    with contextlib.ExitStack() as stack:
        try:
            log = stack.enter_context(open_log(args.log))
        except OSError as e:
            print(f'error: cannot read {args.log}: {e}', file=sys.stderr)
            return 2

        try:
            ranges = load_ranges(tokens, args.cache_dir, refresh=args.refresh_ranges)
        except RangesError as e:
            print(f'error: {e}', file=sys.stderr)
            return 2

        output_handle = None
        if args.output and not args.summary_only:
            try:
                output_handle = stack.enter_context(open(args.output, 'w', encoding='utf-8'))
            except OSError as e:
                print(f'error: cannot write {args.output}: {e}', file=sys.stderr)
                return 2
        elif not args.summary_only:
            output_handle = sys.stdout

        stats = Stats()
        spoofed = Counter()
        lines = iter(log)
        while True:
            try:
                line = next(lines)
            except StopIteration:
                break
            except (OSError, EOFError) as e:
                print(f'error: cannot read {args.log}: {e}', file=sys.stderr)
                return 2
            parsed = parse_line(line, args.ip_field, args.ua_field)
            if parsed is None:
                stats.unparseable += 1
                continue
            ip, ua = parsed
            verdict = classify(parse_ip(ip), ua, tokens, ranges)
            setattr(stats, verdict, getattr(stats, verdict) + 1)
            if verdict == 'accepted':
                if output_handle is not None:
                    output_handle.write(line)
            elif verdict == 'rejected_ip':
                spoofed[ua[:120]] += 1

    write_summary(stats, spoofed, sys.stderr)
    return 0


if __name__ == '__main__':
    sys.exit(main())
