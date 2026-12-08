#!/usr/bin/env python3
"""
verify_crawler.py

Multi-bot extension of Chapter 16's verify-googlebot.py. Loads
published IP ranges for the major search and AI crawlers (Google,
Bing, OpenAI, Anthropic, Apple) and verifies each log line's source
IP against the union of ranges, labeling the request with the
verified crawler name or marking it as spoofed when the User-Agent
claims a crawler whose IP ranges do not match.

The script doubles as a Python module: enrich_logs.py imports
load_all_crawlers and make_classifier from here to perform the same
verification in the DuckDB enrichment pipeline.

CLI usage:
    python verify_crawler.py --input access.log --format combined
    python verify_crawler.py --input access.log --output verified.ndjson
    python verify_crawler.py --input access.log --summary-only
    python verify_crawler.py --input access.log --crawlers googlebot,bingbot

Exit status: 0 on success, 2 on a usage error, an unreadable input,
or IP ranges that could not be loaded (from the network or a cached
copy) unless --allow-missing-ranges is given.

For Googlebot-only workflows, prefer Chapter 16's verify-googlebot.py.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import ipaddress
import json
import os
import ssl
import sys
import tempfile
import time
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

import parse_logs

CACHE_DIR = Path(os.path.expanduser('~/.cache/seo-crawler-ranges'))
CACHE_TTL_SECONDS = 24 * 60 * 60
USER_AGENT = 'VerifyCrawler/1.1 (+chapter-18-tooling)'
FETCH_TIMEOUT_SECONDS = 15

GOOGLE_RANGES = 'https://developers.google.com/static/crawling/ipranges/'


class RangesUnavailable(Exception):
    """A crawler's IP ranges could not be fetched and no cached copy
    exists, so its traffic cannot be verified."""


@dataclass
class Crawler:
    """
    A verifiable crawler.

    name:        canonical lowercase identifier used as the
                 verified_crawler value in enriched logs.
    purpose:     one of 'search', 'ai_training', 'ai_search'. Drives
                 the crawler_purpose column in enrich_logs.py.
    ua_tokens:   substrings to look for in the User-Agent header when
                 evaluating spoofing in the CLI summary. Lookups are
                 case-insensitive.
    ranges_urls: URLs of the published IP-range JSON files (Google's
                 format: {"prefixes": [{"ipv4Prefix": ...}, ...]}).
                 Empty marks the crawler as unverifiable; classify_ip
                 will never match it.
    networks:    parsed ipaddress.ip_network list, populated by
                 load_all_crawlers.
    """
    name: str
    purpose: str
    ua_tokens: tuple[str, ...]
    ranges_urls: tuple[str, ...] = ()
    networks: list = field(default_factory=list)

    @property
    def verifiable(self) -> bool:
        return bool(self.networks)


# Crawler registry, current as of December 2026. Each list uses the
# {"prefixes": [...]} shape Google introduced.
_CRAWLER_DEFS: tuple[Crawler, ...] = (
    Crawler(
        name='googlebot',
        purpose='search',
        # Google's "common crawlers": Googlebot and its Image, Video
        # and News variants, plus Google-InspectionTool, GoogleOther
        # and Google-CloudVertexBot.
        ua_tokens=('Googlebot', 'Google-InspectionTool', 'GoogleOther',
                   'Google-CloudVertexBot'),
        ranges_urls=(GOOGLE_RANGES + 'common-crawlers.json',),
    ),
    Crawler(
        name='special-crawlers',
        purpose='search',
        ua_tokens=('AdsBot-Google', 'Mediapartners-Google',
                   'Storebot-Google', 'Google-Safety', 'GoogleDocs',
                   'Google-Calendar-Importer', 'PlayStore-Google'),
        ranges_urls=(GOOGLE_RANGES + 'special-crawlers.json',),
    ),
    Crawler(
        name='user-triggered-fetchers',
        purpose='search',
        ua_tokens=('FeedFetcher-Google', 'Google-Site-Verification',
                   'Google-Read-Aloud', 'APIs-Google', 'Google-Agent',
                   'GoogleProducer', 'Google-GeminiNotebook'),
        # Google splits these across three lists: fetchers running on
        # Google Cloud (gae.googleusercontent.com), fetchers Google
        # controls (google-proxy-*.google.com), and Google-Agent.
        ranges_urls=(GOOGLE_RANGES + 'user-triggered-fetchers.json',
                     GOOGLE_RANGES + 'user-triggered-fetchers-google.json',
                     GOOGLE_RANGES + 'user-triggered-agents.json'),
    ),
    Crawler(
        name='bingbot',
        purpose='search',
        ua_tokens=('bingbot', 'BingPreview'),
        ranges_urls=('https://www.bing.com/toolbox/bingbot.json',),
    ),
    Crawler(
        name='gptbot',
        purpose='ai_training',
        ua_tokens=('GPTBot',),
        ranges_urls=('https://openai.com/gptbot.json',),
    ),
    Crawler(
        name='oai_searchbot',
        purpose='ai_search',
        ua_tokens=('OAI-SearchBot',),
        ranges_urls=('https://openai.com/searchbot.json',),
    ),
    Crawler(
        name='chatgpt_user',
        purpose='ai_search',
        ua_tokens=('ChatGPT-User',),
        ranges_urls=('https://openai.com/chatgpt-user.json',),
    ),
    Crawler(
        name='claudebot',
        purpose='ai_training',
        # One list covers all three Anthropic bots, so a verified IP
        # cannot tell ClaudeBot (training) from Claude-User or
        # Claude-SearchBot (search); split on the User-Agent if needed.
        ua_tokens=('ClaudeBot', 'Claude-User', 'Claude-SearchBot'),
        ranges_urls=('https://claude.com/crawling/bots.json',),
    ),
    Crawler(
        name='applebot',
        purpose='search',
        ua_tokens=('Applebot',),
        ranges_urls=('https://search.developer.apple.com/applebot.json',),
    ),
)

CRAWLER_NAMES = tuple(c.name for c in _CRAWLER_DEFS)


def cache_path(cache_dir: Path, crawler_name: str, url: str) -> Path:
    basename = Path(urlsplit(url).path).name or 'ranges.json'
    return Path(cache_dir) / f'{crawler_name}--{basename}'


def _ssl_context() -> ssl.SSLContext:
    """Use certifi's CA bundle when installed: python.org builds of
    Python on macOS ship without a usable system CA store."""
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def _read_cache(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if _valid_ranges(data) else None


def _valid_ranges(data) -> bool:
    return isinstance(data, dict) and isinstance(data.get('prefixes'), list)


def _write_cache(path: Path, data: dict) -> None:
    """Write atomically so a concurrent reader never sees half a file."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, suffix='.tmp')
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f)
        os.replace(tmp, path)
    except OSError as exc:
        sys.stderr.write(f'warning: could not cache {path}: {exc}\n')


def _fetch_with_cache(name: str, url: str, cache_dir: Path) -> dict | None:
    """Return the range document for url: a fresh cache entry, else a
    network fetch, else a stale cache entry; None when all fail."""
    cache_file = cache_path(cache_dir, name, url)
    cached = _read_cache(cache_file)
    if cached is not None:
        age = time.time() - cache_file.stat().st_mtime
        if age < CACHE_TTL_SECONDS:
            return cached

    request = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS,
                                    context=_ssl_context()) as resp:
            data = json.load(resp)
        if not _valid_ranges(data):
            raise ValueError('response has no "prefixes" list')
    except (OSError, ValueError) as exc:
        # OSError covers URLError, HTTPError, timeouts and resets
        # mid-body; ValueError covers bad JSON and bad UTF-8.
        if cached is not None:
            sys.stderr.write(
                f'warning: failed to fetch {name} ranges from {url}: {exc}\n'
                f'         using the cached copy from {cache_file}\n')
            return cached
        sys.stderr.write(
            f'warning: failed to fetch {name} ranges from {url}: {exc}\n')
        return None

    _write_cache(cache_file, data)
    return data


def _parse_ranges(data: dict) -> list:
    networks: list = []
    for prefix in data.get('prefixes', []):
        if not isinstance(prefix, dict):
            continue
        cidr = prefix.get('ipv4Prefix') or prefix.get('ipv6Prefix')
        if not cidr:
            continue
        try:
            networks.append(ipaddress.ip_network(cidr, strict=False))
        except ValueError:
            continue
    return networks


def resolve_names(filter_names: Iterable[str] | None) -> tuple[str, ...]:
    """Validate a crawler subset; raise ValueError on unknown names."""
    if not filter_names:
        return CRAWLER_NAMES
    wanted = [n.strip().lower() for n in filter_names if n.strip()]
    unknown = sorted(set(wanted) - set(CRAWLER_NAMES))
    if unknown or not wanted:
        raise ValueError(
            f'unknown crawler name(s): {", ".join(unknown) or "(none given)"}'
            f'; choose from {", ".join(CRAWLER_NAMES)}')
    return tuple(n for n in CRAWLER_NAMES if n in wanted)


def load_all_crawlers(filter_names: Iterable[str] | None = None,
                      cache_dir: Path | str | None = None,
                      strict: bool = False) -> dict[str, Crawler]:
    """
    Load IP ranges for every registered crawler and return them as a
    dict keyed by crawler.name.

    filter_names: if provided, only the named crawlers are loaded;
                  unknown names raise ValueError.
    cache_dir:    where range files are cached (default CACHE_DIR).
    strict:       raise RangesUnavailable when a list cannot be loaded
                  from the network or the cache; otherwise warn and
                  register that crawler with fewer (or no) networks.
    """
    names = resolve_names(filter_names)
    cache_dir = Path(cache_dir) if cache_dir else CACHE_DIR
    loaded: dict[str, Crawler] = {}
    missing: list[str] = []
    for definition in _CRAWLER_DEFS:
        if definition.name not in names:
            continue
        crawler = Crawler(
            name=definition.name,
            purpose=definition.purpose,
            ua_tokens=definition.ua_tokens,
            ranges_urls=definition.ranges_urls,
        )
        for url in definition.ranges_urls:
            data = _fetch_with_cache(definition.name, url, cache_dir)
            if data is None:
                missing.append(f'{definition.name} ({url})')
            else:
                crawler.networks.extend(_parse_ranges(data))
        if not definition.ranges_urls:
            sys.stderr.write(f'warning: {definition.name} has no published '
                             'IP ranges; it cannot be verified\n')
        loaded[definition.name] = crawler

    if missing and strict:
        raise RangesUnavailable(
            'no IP ranges (live or cached) for: ' + '; '.join(missing))
    return loaded


def parse_ip(ip_str: str):
    ip_str = ip_str.strip().strip('[]')
    ip = ipaddress.ip_address(ip_str)
    # Dual-stack listeners log IPv4 clients as ::ffff:a.b.c.d.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


def classify_ip(ip_str: str, crawlers: dict[str, Crawler]) -> str | None:
    """
    Return the name of the crawler whose IP ranges include ip_str,
    or None if no crawler matches (or the IP is malformed).
    """
    if not ip_str:
        return None
    try:
        ip = parse_ip(ip_str)
    except ValueError:
        return None
    for name, crawler in crawlers.items():
        if any(ip.version == net.version and ip in net
               for net in crawler.networks):
            return name
    return None


def make_classifier(crawlers: dict[str, Crawler],
                    cache_size: int = 65536) -> Callable[[str], str | None]:
    """classify_ip bound to crawlers, memoized: crawler traffic comes
    from a few thousand addresses, so most rows are cache hits."""
    @functools.lru_cache(maxsize=cache_size)
    def classify(ip_str: str) -> str | None:
        return classify_ip(ip_str, crawlers)
    return classify


def ua_claims_any_crawler(ua: str, crawlers: dict[str, Crawler]) -> str | None:
    """Return the name of the first crawler whose UA tokens appear in ua."""
    if not ua:
        return None
    ua_lower = ua.lower()
    for name, crawler in crawlers.items():
        if any(token.lower() in ua_lower for token in crawler.ua_tokens):
            return name
    return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


@dataclass
class VerificationStats:
    total: int = 0
    verified: Counter = field(default_factory=Counter)
    spoofed: Counter = field(default_factory=Counter)
    # UA claims a crawler whose ranges are not loaded: no verdict.
    unverifiable: Counter = field(default_factory=Counter)
    unparseable: int = 0


def run(args) -> int:
    try:
        crawlers = load_all_crawlers(
            args.crawlers.split(',') if args.crawlers else None,
            cache_dir=args.cache_dir,
            strict=not args.allow_missing_ranges,
        )
        paths = parse_logs.expand_inputs(args.input)
    except (ValueError, RangesUnavailable, parse_logs.InputError) as exc:
        sys.stderr.write(f'error: {exc}\n')
        return 2

    classify = make_classifier(crawlers)
    parser = parse_logs.PARSERS.get(args.format) if args.format else None
    stats = VerificationStats()

    with contextlib.ExitStack() as stack:
        if args.summary_only:
            out_handle = None
        elif args.output:
            out_handle = stack.enter_context(
                open(args.output, 'w', encoding='utf-8'))
        else:
            out_handle = sys.stdout
        try:
            for path in paths:
                f = stack.enter_context(parse_logs.open_input(path))
                for line in f:
                    if not line.strip():
                        continue
                    if parser is None:
                        parser = parse_logs.PARSERS[
                            parse_logs.detect_format(line)]
                    record = parser(line)
                    if record is None:
                        stats.unparseable += 1
                        continue
                    _tally(record, crawlers, classify, stats, out_handle)
        except (OSError, EOFError) as exc:
            sys.stderr.write(f'error: cannot read input: {exc}\n')
            return 2

    _write_summary(stats, sys.stderr)
    return 0


def _tally(record: dict, crawlers: dict[str, Crawler], classify,
           stats: VerificationStats, out_handle) -> None:
    stats.total += 1
    ip_match = classify(record['remote_addr'])
    if ip_match:
        stats.verified[ip_match] += 1
        record['verified_crawler'] = ip_match
        record['crawler_purpose'] = crawlers[ip_match].purpose
        if out_handle is not None:
            out_handle.write(json.dumps(record) + '\n')
        return
    ua_match = ua_claims_any_crawler(record.get('user_agent', ''), crawlers)
    if ua_match is None:
        return
    if crawlers[ua_match].verifiable:
        stats.spoofed[ua_match] += 1
    else:
        stats.unverifiable[ua_match] += 1


def _write_summary(stats: VerificationStats, stream) -> None:
    stream.write('\nverification summary\n')
    stream.write('-' * 60 + '\n')
    stream.write(f'total parsed:     {stats.total:>10}\n')
    stream.write(f'unparseable:      {stats.unparseable:>10}\n')

    verified_total = sum(stats.verified.values())
    stream.write(f'verified total:   {verified_total:>10}\n')
    if stats.verified:
        stream.write('\nverified by crawler:\n')
        for name, count in stats.verified.most_common():
            stream.write(f'  {name:25s} {count:>10}\n')

    if stats.spoofed:
        stream.write('\nspoofed (UA claims crawler, IP does not match):\n')
        for name, count in stats.spoofed.most_common():
            stream.write(f'  {name:25s} {count:>10}\n')

    if stats.unverifiable:
        stream.write('\nunverifiable (UA claims crawler, no IP ranges '
                     'loaded):\n')
        for name, count in stats.unverifiable.most_common():
            stream.write(f'  {name:25s} {count:>10}\n')


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--input', required=True,
                        help='Input log file or quoted glob; gzip is '
                             'detected from the content; - for stdin')
    parser.add_argument('--output',
                        help='Write verified records as JSON Lines '
                             '(default stdout)')
    parser.add_argument('--format', choices=sorted(parse_logs.PARSERS),
                        help='Input log format, autodetected if omitted '
                             '(see parse_logs.py)')
    parser.add_argument('--crawlers',
                        help='Comma-separated subset of: '
                             + ', '.join(CRAWLER_NAMES))
    parser.add_argument('--summary-only', action='store_true',
                        help='Suppress filtered log output')
    parser.add_argument('--cache-dir', type=Path, default=CACHE_DIR,
                        help=f'IP-range cache directory (default {CACHE_DIR})')
    parser.add_argument('--allow-missing-ranges', action='store_true',
                        help='Warn instead of failing when a range list '
                             'cannot be loaded')
    args = parser.parse_args(argv)
    return run(args)


if __name__ == '__main__':
    sys.exit(main())
