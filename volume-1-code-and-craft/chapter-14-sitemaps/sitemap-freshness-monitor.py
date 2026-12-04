#!/usr/bin/env python3
"""
sitemap-freshness-monitor.py

Validate that <lastmod> values in a sitemap correspond to actual content
changes, by hashing the visible page content of a sample of URLs and
comparing against a JSON state file across runs.

The two failure modes this catches that pure-static analysis cannot:

  - Overactive <lastmod>: a URL's <lastmod> advanced between runs but the
    hashed visible content did not change. Signature of a sitemap
    generator deriving <lastmod> from a deploy timestamp or row-level
    updated_at rather than a content-level timestamp.

  - Stale <lastmod>: the hashed visible content changed between runs but
    <lastmod> did not advance. Signature of a sitemap generator missing
    a content-change trigger, or of editorial edits that bypass the
    content_updated_at update path.

A <lastmod> that moves backwards between runs is reported too.

State is persisted as JSON between runs so the script can run on a
schedule (daily, weekly) and accumulate signal. A URL that cannot be
fetched keeps its previous state, so the next successful run compares
across the gap. A custom CSS or XPath selector can be passed to scope
the content hash to a specific region of the page if the default
heuristic is too broad or too narrow; changing the selector starts a
new baseline instead of reporting every URL as changed.

The default content-extraction heuristic prefers <main> or <article>
if present, otherwise falls back to <body>, and in both cases strips
<script>, <style>, <nav>, <header>, <footer>, <aside>, and <noscript>
before hashing.

Exit codes: 0 no errors, 1 at least one error finding, 2 usage error,
an unreadable state file, or (with no errors) URLs or sitemaps that
could not be fetched. Overactive, stale, and regressed <lastmod>
findings are warnings.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
import urllib.parse
import zlib
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta, timezone

import requests
from lxml import etree, html
from lxml.cssselect import CSSSelector, SelectorError

MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_INDEX_DEPTH = 5
USER_AGENT = 'SitemapFreshnessMonitor/2.0 (+chapter-14-tooling)'
DEFAULT_TIMEOUT = 15
DEFAULT_SAMPLE_SIZE = 50
DEFAULT_STATE_FILE = '.sitemap-freshness-state.json'
STRIP_TAGS = ('script', 'style', 'nav', 'header', 'footer', 'aside', 'noscript')
# Stored with each hash. A hash made by a different extractor version,
# or with a different --selector, is not compared; it is replaced.
# Version 2 keeps the text that follows a stripped element.
EXTRACTOR_VERSION = 2

# W3C Datetime (https://www.w3.org/TR/NOTE-datetime).
W3C_DATETIME = re.compile(
    r'^(?P<y>\d{4})(?:-(?P<mo>\d{2})(?:-(?P<d>\d{2})'
    r'(?:T(?P<h>\d{2}):(?P<mi>\d{2})(?::(?P<s>\d{2})(?:\.\d+)?)?'
    r'(?P<tz>Z|[+-]\d{2}:\d{2}))?)?)?$'
)


class StateError(Exception):
    """The state file exists but cannot be used."""


@dataclass
class Finding:
    severity: str  # error, warning, info, or unverified (a fetch failed)
    check: str
    target_url: str | None
    detail: str


@dataclass
class Report:
    findings: list = field(default_factory=list)

    def add(self, severity, check, target_url, detail):
        self.findings.append(Finding(severity, check, target_url, detail))

    @property
    def has_errors(self):
        return any(f.severity == 'error' for f in self.findings)

    def exit_code(self):
        if self.has_errors:
            return 1
        if any(f.severity == 'unverified' for f in self.findings):
            return 2
        return 0

    def to_dict(self):
        return {'findings': [asdict(f) for f in self.findings]}


def http_get(url, **kwargs):
    return requests.get(
        url,
        headers={'User-Agent': USER_AGENT},
        timeout=DEFAULT_TIMEOUT,
        **kwargs,
    )


def parse_lastmod(value):
    """The <lastmod> value as an aware datetime (date-only values are
    midnight UTC), or None if it is not a valid W3C Datetime."""
    m = W3C_DATETIME.match(value)
    if not m:
        return None
    try:
        tz = UTC
        if m['tz'] and m['tz'] != 'Z':
            sign = 1 if m['tz'][0] == '+' else -1
            hours, minutes = int(m['tz'][1:3]), int(m['tz'][4:6])
            if minutes > 59:
                return None
            tz = timezone(sign * timedelta(hours=hours, minutes=minutes))
        return datetime(
            int(m['y']), int(m['mo'] or 1), int(m['d'] or 1),
            int(m['h'] or 0), int(m['mi'] or 0), int(m['s'] or 0),
            tzinfo=tz,
        )
    except ValueError:
        return None


def is_valid_lastmod(value):
    return parse_lastmod(value) is not None


# --- Fetching and parsing sitemaps -----------------------------------------

def _read_limited(resp, limit):
    """The response body, or None if it is longer than limit bytes."""
    body = bytearray()
    for chunk in resp.iter_content(64 * 1024):
        body += chunk
        if len(body) > limit:
            return None
    return bytes(body)


def gunzip_limited(data, limit):
    """Decompress gzip data without ever holding more than limit + 1
    bytes. Returns None when the output is over the limit; raises
    ValueError for a corrupt or truncated stream."""
    d = zlib.decompressobj(wbits=16 + zlib.MAX_WBITS)
    try:
        out = d.decompress(data, limit + 1)
    except zlib.error as e:
        raise ValueError(str(e)) from e
    if len(out) > limit:
        return None
    if not d.eof:
        raise ValueError('the gzip stream is truncated')
    return out


def fetch_sitemap_bytes(url, report):
    try:
        resp = http_get(url, stream=True)
        if resp.status_code != 200:
            report.add(
                'error', 'sitemap_fetch', url,
                f'sitemap returned HTTP {resp.status_code}',
            )
            return None
        raw = _read_limited(resp, MAX_UNCOMPRESSED_BYTES)
    except requests.RequestException as e:
        report.add('unverified', 'sitemap_fetch', url, f'fetch failed: {e}')
        return None
    too_big = f'uncompressed size exceeds {MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MB'
    if raw is None:
        report.add('error', 'size', url, too_big)
        return None
    if raw[:2] == b'\x1f\x8b':
        try:
            raw = gunzip_limited(raw, MAX_UNCOMPRESSED_BYTES)
        except ValueError as e:
            report.add('error', 'gzip', url, f'bad gzip payload: {e}')
            return None
        if raw is None:
            report.add('error', 'size', url, too_big)
            return None
    return raw


def parse_sitemap_xml(raw, sitemap_url, report):
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    try:
        root = etree.fromstring(raw, parser=parser)
    except etree.XMLSyntaxError as e:
        report.add('error', 'xml_syntax', sitemap_url, f'malformed XML: {e}')
        return None
    if root is None:
        report.add('error', 'xml_syntax', sitemap_url, 'empty document')
        return None
    return root


def _local(tag):
    """Element name without its namespace ('' for comments and PIs)."""
    return etree.QName(tag).localname if isinstance(tag, str) else ''


def _child_text(elem, name):
    for child in elem:
        if _local(child.tag) == name and (child.text or '').strip():
            return child.text.strip()
    return None


def collect_entries(root, sitemap_url, report, depth=0, seen=None):
    """Every {'loc', 'lastmod'} entry, following sitemap indexes."""
    seen = seen if seen is not None else {sitemap_url}
    tag = _local(root.tag)
    if tag == 'sitemapindex':
        if depth >= MAX_INDEX_DEPTH:
            report.add(
                'error', 'sitemap_depth', sitemap_url,
                f'sitemap index nesting exceeds {MAX_INDEX_DEPTH} levels',
            )
            return []
        entries = []
        for child in root:
            child_url = _child_text(child, 'loc') if _local(child.tag) == 'sitemap' else None
            if child_url is None or child_url in seen:
                continue
            seen.add(child_url)
            raw = fetch_sitemap_bytes(child_url, report)
            if raw is None:
                continue
            child_root = parse_sitemap_xml(raw, child_url, report)
            if child_root is None:
                continue
            entries.extend(collect_entries(child_root, child_url, report, depth + 1, seen))
        return entries

    if tag == 'urlset':
        entries = []
        for child in root:
            if _local(child.tag) != 'url':
                continue
            loc = _child_text(child, 'loc')
            if loc:
                entries.append({'loc': loc, 'lastmod': _child_text(child, 'lastmod')})
        return entries

    report.add(
        'error', 'not_a_sitemap', sitemap_url,
        f'root element is <{tag}>, not <urlset> or <sitemapindex>',
    )
    return []


# --- Content hashing ---------------------------------------------------------

def compile_selector(selector):
    """An lxml XPath or CSSSelector. Selectors that begin with /, ./,
    or ( are XPath; everything else is CSS, the same convention most
    lxml tooling uses. Raises etree.XPathError or SelectorError."""
    if selector.startswith(('/', './', '(')):
        return etree.XPath(selector)
    return CSSSelector(selector, translator='html')


def extract_visible_text(body_bytes, selector):
    """
    Render the response body to a normalized text string for hashing.

    If a CSS selector is provided, only the matched subtree is hashed.
    Otherwise, prefer <main> or <article>, fall back to <body>. In every
    branch, STRIP_TAGS are removed before serialization so changes to
    navigation chrome or analytics inline scripts do not falsely signal a
    content change. The text after a removed element is kept.
    """
    try:
        tree = html.document_fromstring(body_bytes)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError):
        return ''

    if selector:
        try:
            matches = compile_selector(selector)(tree)
        except (etree.XPathError, SelectorError):
            matches = []
        roots = [m for m in matches if isinstance(m, html.HtmlElement)]
        if not roots:
            return ''
    else:
        roots = (
            tree.cssselect('main')
            or tree.cssselect('article')
            or tree.cssselect('body')
            or [tree]
        )

    parts = []
    for root in roots:
        # Collect first: removing elements while iterating skips some.
        for el in [e for e in root.iter(*STRIP_TAGS) if e is not root]:
            if el.getparent() is not None:
                el.drop_tree()  # unlike remove(), keeps el.tail
        text = root.text_content()
        parts.append(re.sub(r'\s+', ' ', text).strip())
    return '\n'.join(p for p in parts if p)


def hash_content(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def fetch_and_hash(url, selector, report):
    try:
        resp = http_get(url, allow_redirects=True)
    except requests.RequestException as e:
        report.add('unverified', 'url_fetch', url, f'fetch failed: {e}')
        return None
    if resp.status_code != 200:
        report.add(
            'warning', 'url_status', url,
            f'final status {resp.status_code}; skipping content hash',
        )
        return None
    text = extract_visible_text(resp.content, selector)
    if not text:
        report.add(
            'warning', 'empty_extract', url,
            'extracted visible text was empty; skipping content hash',
        )
        return None
    return hash_content(text)


# --- State -------------------------------------------------------------------

def load_state(path):
    """The state dict, {} if the file does not exist. A file that
    exists but cannot be read raises StateError rather than being
    replaced, which would throw away its history."""
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding='utf-8') as f:
            state = json.load(f)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise StateError(f'cannot read state file {path}: {e}') from e
    if not isinstance(state, dict) or not all(isinstance(v, dict) for v in state.values()):
        raise StateError(f'state file {path} is not a JSON object of per-URL records')
    return state


def save_state(path, state):
    """Write via a temporary file and rename, so an interrupted run
    cannot leave a half-written state file."""
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(dir=directory, prefix='.freshness-', suffix='.tmp')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(state, f, indent=2, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def comparable(prior, selector):
    """Whether the prior hash was made the same way as this run's."""
    return (
        prior.get('content_hash') is not None
        and prior.get('extractor', 1) == EXTRACTOR_VERSION
        and prior.get('selector') == selector
    )


def compare_against_state(entry, prior, current_hash, report):
    """
    Emit overactive / stale / regressed findings by comparing this
    run's lastmod and content hash against the prior run's recorded
    values.
    """
    url = entry['loc']
    lastmod = entry['lastmod']
    prior_lastmod = prior.get('lastmod')
    prior_hash = prior.get('content_hash')

    if prior_hash is None or current_hash is None:
        return

    current_dt = parse_lastmod(lastmod) if lastmod else None
    prior_dt = parse_lastmod(prior_lastmod) if prior_lastmod else None
    if current_dt and prior_dt:
        lastmod_advanced = current_dt > prior_dt
        if current_dt < prior_dt:
            report.add(
                'warning', 'lastmod_regressed', url,
                f'<lastmod> moved backwards from {prior_lastmod} to {lastmod}',
            )
    else:
        lastmod_advanced = bool(current_dt and not prior_lastmod)

    content_changed = current_hash != prior_hash

    if lastmod_advanced and not content_changed:
        report.add(
            'warning', 'overactive_lastmod', url,
            f'<lastmod> advanced from {prior_lastmod} to {lastmod} '
            'but hashed visible content is unchanged',
        )
    elif content_changed and not lastmod_advanced:
        report.add(
            'warning', 'stale_lastmod', url,
            f'visible content changed but <lastmod> did not advance '
            f'(still {lastmod or "absent"})',
        )


def run(sitemap_url, args, report):
    # Read the state before fetching anything, so a bad state file
    # stops the run without spending requests.
    state = load_state(args.state_file)

    raw = fetch_sitemap_bytes(sitemap_url, report)
    if raw is None:
        return None
    root = parse_sitemap_xml(raw, sitemap_url, report)
    if root is None:
        return None
    entries = collect_entries(root, sitemap_url, report)

    for entry in entries:
        if entry['lastmod'] and not is_valid_lastmod(entry['lastmod']):
            report.add(
                'error', 'lastmod_format', entry['loc'],
                f'invalid W3C datetime: {entry["lastmod"]}',
            )
        elif not entry['lastmod']:
            report.add(
                'info', 'lastmod_missing', entry['loc'],
                'no <lastmod> declared for this URL',
            )

    new_state = dict(state)
    now = datetime.now(UTC).isoformat()
    rebaselined = 0

    for entry in entries[: args.sample]:
        url = entry['loc']
        current_hash = fetch_and_hash(url, args.selector, report)
        if current_hash is None:
            # Keep the prior record, so the next successful fetch is
            # compared with the last known content and <lastmod>.
            continue
        prior = state.get(url, {})
        if comparable(prior, args.selector):
            compare_against_state(entry, prior, current_hash, report)
        elif prior.get('content_hash') is not None:
            rebaselined += 1
        new_state[url] = {
            'lastmod': entry['lastmod'],
            'content_hash': current_hash,
            'selector': args.selector,
            'extractor': EXTRACTOR_VERSION,
            'last_seen': now,
        }

    if rebaselined:
        report.add(
            'info', 'baseline_reset', None,
            f'{rebaselined} URL(s) were last hashed with a different '
            '--selector or extractor version; recorded a new baseline '
            'instead of comparing',
        )

    # URLs not sampled this run keep their records, so a smaller
    # sample window does not erase accumulated history.
    save_state(args.state_file, new_state)
    return new_state


def http_url(value):
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise argparse.ArgumentTypeError(f'not an http(s) URL: {value!r}')
    return value


def non_negative_int(value):
    try:
        number = int(value)
    except ValueError:
        number = -1
    if number < 0:
        raise argparse.ArgumentTypeError(f'expected a whole number >= 0, got {value!r}')
    return number


def selector_arg(value):
    try:
        compile_selector(value)
    except (etree.XPathError, SelectorError) as e:
        raise argparse.ArgumentTypeError(f'invalid selector {value!r}: {e}') from e
    return value


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        '--sitemap', required=True, type=http_url,
        help='Sitemap or sitemap index URL',
    )
    parser.add_argument(
        '--sample', type=non_negative_int, default=DEFAULT_SAMPLE_SIZE,
        help='URLs to fetch and hash this run (the first N in the sitemap)',
    )
    parser.add_argument(
        '--selector', type=selector_arg,
        help=(
            'Optional CSS or XPath selector to scope the content hash. '
            'Selectors starting with /, ./, or ( are treated as XPath.'
        ),
    )
    parser.add_argument(
        '--state-file', default=DEFAULT_STATE_FILE,
        help='JSON file used to persist per-URL hashes across runs',
    )
    parser.add_argument('--output', help='Write JSON report to this file')
    args = parser.parse_args()

    report = Report()
    try:
        run(args.sitemap, args, report)
    except StateError as e:
        print(f'error: {e}. Fix or delete it to start a new baseline.', file=sys.stderr)
        return 2

    if args.output:
        with open(args.output, 'w') as f:
            json.dump(report.to_dict(), f, indent=2)
    else:
        json.dump(report.to_dict(), sys.stdout, indent=2)
        print()

    return report.exit_code()


if __name__ == '__main__':
    sys.exit(main())
