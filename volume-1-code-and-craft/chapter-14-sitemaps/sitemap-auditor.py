#!/usr/bin/env python3
"""
sitemap-auditor.py

Audit a sitemap (or sitemap index) against the failure modes
catalogued in Chapter 14 of SEO for Engineers, Volume 1.

Sitemap-level checks:
  1. Content-Type header correctness.
  2. Gzip decompression and size limit (50 MB uncompressed).
  3. Well-formed XML (hardened parser, no external entities), with a
     <urlset> or <sitemapindex> root in the sitemaps.org namespace.
  4. URL count limit (50,000 per sitemap or index).
  5. <lastmod> validity (W3C Datetime) and dates in the future.
  6. <lastmod> distribution sanity (deploy-timestamp bug detector).

Per-URL checks (on the first --sample URLs of each sitemap):
  7. Robots.txt allowance for Googlebot (RFC 9309 matching).
  8. HTTP status code, with redirect chain walking.
  9. Redirect chain length.
 10. X-Robots-Tag and <meta name="robots|googlebot"> noindex.
 11. Canonical tag (or Link header) match, and the URL's
     trailing-slash form when --canonical-form is set.
 12. Staging-domain leak.

Exit codes: 0 no errors, 1 at least one error finding, 2 usage error
or (with no errors) checks that could not run because a fetch failed.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
import zlib
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta, timezone

import requests
from lxml import etree, html

MAX_URLS_PER_SITEMAP = 50_000
MAX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024
MAX_LOC_LENGTH = 2048
SITEMAP_NS = 'http://www.sitemaps.org/schemas/sitemap/0.9'
USER_AGENT = 'SitemapAuditor/2.0 (+chapter-14-tooling)'
# robots.txt rules are evaluated for this crawler's group, falling
# back to the * group, the way Google does.
ROBOTS_AGENT = 'googlebot'
DEFAULT_TIMEOUT = 15
DEFAULT_SAMPLE_SIZE = 50
MAX_REDIRECTS_FOLLOWED = 10
# A <lastmod> this far past the audit time is reported as a future date.
FUTURE_LASTMOD_TOLERANCE = timedelta(days=1)

# Words that mark a non-production subdomain ("staging.example.com",
# "api-dev.example.com") and top-level domains that never serve the
# public web. Only labels left of the registrable domain are checked,
# so "mysite.dev" and "dev.to" are not flagged.
STAGING_WORDS = {'staging', 'stage', 'dev', 'test', 'preview'}
NON_PUBLIC_TLDS = {'local', 'localhost', 'test', 'internal', 'invalid'}

NOINDEX_DIRECTIVES = {'noindex', 'none'}
GOOGLE_ROBOTS_AGENTS = {'robots', 'googlebot', ''}
# Directives that take a value after a colon, so "max-snippet: 0" is
# not mistaken for a user-agent prefix in X-Robots-Tag.
VALUED_ROBOTS_DIRECTIVES = {
    'max-snippet', 'max-image-preview', 'max-video-preview',
    'unavailable_after',
}

# W3C Datetime (https://www.w3.org/TR/NOTE-datetime): YYYY, YYYY-MM,
# YYYY-MM-DD, or a date with hh:mm, hh:mm:ss or hh:mm:ss.s and a
# required time zone.
W3C_DATETIME = re.compile(
    r'^(?P<y>\d{4})(?:-(?P<mo>\d{2})(?:-(?P<d>\d{2})'
    r'(?:T(?P<h>\d{2}):(?P<mi>\d{2})(?::(?P<s>\d{2})(?:\.\d+)?)?'
    r'(?P<tz>Z|[+-]\d{2}:\d{2}))?)?)?$'
)


@dataclass
class Finding:
    severity: str  # error, warning, or unverified (a fetch failed)
    check: str
    sitemap_url: str
    target_url: str | None
    detail: str


@dataclass
class Report:
    findings: list = field(default_factory=list)
    sitemaps: int = 0
    urls: int = 0
    urls_checked: int = 0

    def add(self, severity, check, sitemap_url, target_url, detail):
        self.findings.append(
            Finding(severity, check, sitemap_url, target_url, detail)
        )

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
        return {
            'summary': {
                'sitemaps': self.sitemaps,
                'urls': self.urls,
                'urls_checked': self.urls_checked,
            },
            'findings': [asdict(f) for f in self.findings],
        }


def http_get(url, **kwargs):
    return requests.get(
        url,
        headers={'User-Agent': USER_AGENT},
        timeout=DEFAULT_TIMEOUT,
        **kwargs,
    )


# --- <lastmod> -------------------------------------------------------------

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


def check_lastmods(entries, sitemap_url, report, now=None):
    now = now or datetime.now(UTC)
    timestamps = []
    for entry in entries:
        if not entry['lastmod']:
            continue
        parsed = parse_lastmod(entry['lastmod'])
        if parsed is None:
            report.add(
                'error', 'lastmod_format', sitemap_url, entry['loc'],
                f'invalid W3C datetime: {entry["lastmod"]}',
            )
            continue
        if parsed > now + FUTURE_LASTMOD_TOLERANCE:
            report.add(
                'warning', 'lastmod_in_future', sitemap_url, entry['loc'],
                f'<lastmod> {entry["lastmod"]} is in the future',
            )
        timestamps.append(parsed)
    if len(timestamps) <= 10:
        return
    spread = (max(timestamps) - min(timestamps)).total_seconds()
    if spread < 3600:
        report.add(
            'warning', 'lastmod_distribution', sitemap_url, None,
            f'{len(timestamps)} URLs share a <lastmod> window under 1 hour; '
            'likely a deploy-timestamp bug',
        )


# --- URL helpers -----------------------------------------------------------

def loc_problem(loc):
    """Why a <loc> value cannot be used, or None."""
    parsed = urllib.parse.urlsplit(loc)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        return 'not an absolute http(s) URL'
    if len(loc) > MAX_LOC_LENGTH:
        return f'{len(loc)} characters; the limit is {MAX_LOC_LENGTH}'
    return None


def looks_like_staging(url):
    host = (urllib.parse.urlsplit(url).hostname or '').lower().rstrip('.')
    labels = host.split('.')
    if labels[-1] in NON_PUBLIC_TLDS:
        return True
    words = {w for label in labels[:-2] for w in label.split('-')}
    return bool(words & STAGING_WORDS)


def _origin(url):
    parsed = urllib.parse.urlsplit(url)
    return f'{parsed.scheme}://{parsed.netloc}'.lower()


def same_url(a, b):
    """Equal apart from scheme/host case, a default port, an empty
    path, and the fragment. The path and query must match exactly, so
    "/a" and "/a/" are different URLs."""
    def key(url):
        p = urllib.parse.urlsplit(url)
        port = p.port
        if (p.scheme, port) in (('http', 80), ('https', 443)):
            port = None
        host = (p.hostname or '') + (f':{port}' if port else '')
        return (p.scheme.lower(), host, p.path or '/', p.query)
    return key(a) == key(b)


def form_problem(url, form):
    """Whether the URL's path breaks the site's trailing-slash form.
    Paths whose last segment looks like a file (has a dot) are exempt
    from the trailing_slash form."""
    path = urllib.parse.urlsplit(url).path or '/'
    if form == 'trailing_slash' and not path.endswith('/'):
        if '.' not in path.rsplit('/', 1)[-1]:
            return 'path does not end with a slash'
    elif form == 'no_trailing_slash' and path != '/' and path.endswith('/'):
        return 'path ends with a slash'
    return None


# --- robots.txt ------------------------------------------------------------

def _encode(value):
    # Percent-encode characters that are not already, so rules and
    # paths compare in the same form.
    return urllib.parse.quote(value, safe="/?=&*$%:@!'()+,;~-._")


def parse_robots(text):
    """Map each user-agent (lowercased product token) to its list of
    (allow, path) rules. Groups naming the same agent are merged."""
    groups = {}
    agents = []
    in_rules = False
    for raw in text.splitlines():
        line = raw.split('#', 1)[0].strip()
        key, sep, value = line.partition(':')
        if not sep:
            continue
        key, value = key.strip().lower(), value.strip()
        if key == 'user-agent':
            if in_rules:
                agents, in_rules = [], False
            agent = value.split('/', 1)[0].strip().lower()
            agents.append(agent)
            groups.setdefault(agent, [])
        elif key in ('allow', 'disallow') and agents:
            in_rules = True
            if value:
                for agent in agents:
                    groups[agent].append((key == 'allow', _encode(value)))
    return groups


def _rule_matches(rule, target):
    anchored = rule.endswith('$')
    body = rule[:-1] if anchored else rule
    pattern = '.*'.join(re.escape(part) for part in body.split('*'))
    return re.match(pattern + ('$' if anchored else ''), target) is not None


def robots_allows(groups, url, agent=ROBOTS_AGENT):
    """RFC 9309: use the agent's group (or *), the longest matching
    rule wins, and allow wins a tie."""
    rules = groups.get(agent, groups.get('*'))
    if not rules:
        return True
    parsed = urllib.parse.urlsplit(url)
    target = _encode((parsed.path or '/') + (f'?{parsed.query}' if parsed.query else ''))
    if target == '/robots.txt':
        return True
    best_length, allowed = -1, True
    for allow, rule in rules:
        if _rule_matches(rule, target):
            length = len(rule)
            if length > best_length or (length == best_length and allow):
                best_length, allowed = length, allow
    return allowed


class RobotsCache:
    """robots.txt per origin. A 4xx means no restrictions (as Google
    treats it); a 5xx or 429 is reported once, since Google then stops
    crawling the site; a fetch failure is reported as unverified."""

    def __init__(self, report):
        self.report = report
        self.groups = {}

    def allows(self, url, sitemap_url):
        origin = _origin(url)
        if origin not in self.groups:
            self.groups[origin] = self._load(origin, sitemap_url)
        groups = self.groups[origin]
        return None if groups is None else robots_allows(groups, url)

    def _load(self, origin, sitemap_url):
        robots_url = origin + '/robots.txt'
        try:
            resp = http_get(robots_url)
        except requests.RequestException as e:
            self.report.add(
                'unverified', 'robots_fetch', sitemap_url, robots_url,
                f'could not fetch robots.txt, robots checks skipped: {e}',
            )
            return None
        if resp.status_code == 429 or resp.status_code >= 500:
            self.report.add(
                'error', 'robots_unavailable', sitemap_url, robots_url,
                f'robots.txt returned HTTP {resp.status_code}; Google '
                'treats the whole site as disallowed while this lasts',
            )
            return None
        if resp.status_code != 200:
            return {}
        # RFC 9309 robots.txt is UTF-8, whatever the Content-Type says.
        return parse_robots(resp.content.decode('utf-8', 'replace'))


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
                'error', 'sitemap_fetch', url, None,
                f'sitemap returned HTTP {resp.status_code}',
            )
            return None
        raw = _read_limited(resp, MAX_UNCOMPRESSED_BYTES)
    except requests.RequestException as e:
        report.add('unverified', 'sitemap_fetch', url, None, f'fetch failed: {e}')
        return None
    too_big = f'uncompressed size exceeds {MAX_UNCOMPRESSED_BYTES // (1024 * 1024)} MB'
    if raw is None:
        report.add('error', 'size', url, None, too_big)
        return None

    content_type = (resp.headers.get('Content-Type') or '').lower()
    if not any(token in content_type for token in ('xml', 'gzip')):
        report.add(
            'warning', 'content_type', url, None,
            f'expected application/xml or application/gzip, '
            f'got {content_type or "no Content-Type"}',
        )

    if raw[:2] == b'\x1f\x8b':
        try:
            raw = gunzip_limited(raw, MAX_UNCOMPRESSED_BYTES)
        except ValueError as e:
            report.add('error', 'gzip', url, None, f'bad gzip payload: {e}')
            return None
        if raw is None:
            report.add('error', 'size', url, None, too_big)
            return None
    return raw


def parse_sitemap_xml(raw, sitemap_url, report):
    parser = etree.XMLParser(
        resolve_entities=False,
        no_network=True,
        huge_tree=False,
    )
    try:
        root = etree.fromstring(raw, parser=parser)
    except etree.XMLSyntaxError as e:
        report.add('error', 'xml_syntax', sitemap_url, None, f'malformed XML: {e}')
        return None
    if root is None:
        report.add('error', 'xml_syntax', sitemap_url, None, 'empty document')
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


def collect_entries(root, sitemap_url, report):
    """(entries, is_index). Index entries are child sitemap URLs;
    urlset entries are {'loc', 'lastmod'} dicts. Elements are matched
    by local name, so a sitemap in the wrong namespace is reported once
    and still audited."""
    tag = _local(root.tag)
    if tag not in ('urlset', 'sitemapindex'):
        report.add(
            'error', 'not_a_sitemap', sitemap_url, None,
            f'root element is <{tag}>, not <urlset> or <sitemapindex>',
        )
        return [], False
    namespace = etree.QName(root.tag).namespace
    if namespace != SITEMAP_NS:
        report.add(
            'warning', 'sitemap_namespace', sitemap_url, None,
            f'<{tag}> is in namespace {namespace or "(none)"}, '
            f'not {SITEMAP_NS}',
        )
    wrapper = 'sitemap' if tag == 'sitemapindex' else 'url'
    entries = []
    for child in root:
        if _local(child.tag) != wrapper:
            continue
        loc = _child_text(child, 'loc')
        if loc is None:
            report.add(
                'error', 'missing_loc', sitemap_url, None,
                f'a <{wrapper}> entry has no <loc>',
            )
            continue
        if tag == 'sitemapindex':
            entries.append(loc)
        else:
            entries.append({'loc': loc, 'lastmod': _child_text(child, 'lastmod')})
    return entries, tag == 'sitemapindex'


# --- Per-URL checks --------------------------------------------------------

def walk_redirects(url, max_follow=MAX_REDIRECTS_FOLLOWED):
    """Follow redirects one hop at a time, resolving each Location
    against the URL that sent it. Returns (hops, final_response,
    problem): problem is None, 'loop', 'too_many_redirects', or
    ('fetch', exception)."""
    hops = []
    seen = {url}
    current = url
    while True:
        try:
            resp = http_get(current, allow_redirects=False)
        except requests.RequestException as e:
            return hops, None, ('fetch', e)
        if not resp.is_redirect:
            return hops, resp, None
        if len(hops) >= max_follow:
            return hops, resp, 'too_many_redirects'
        nxt = urllib.parse.urljoin(current, resp.headers['Location'])
        hops.append((current, resp.status_code, nxt))
        if nxt in seen:
            return hops, resp, 'loop'
        seen.add(nxt)
        current = nxt


def x_robots_noindex(header_value):
    """True if an X-Robots-Tag value keeps the page out of Google's
    index: noindex or none, unscoped or for googlebot. A directive
    scoped to another crawler ("bingbot: noindex") does not count."""
    agent = ''
    for token in header_value.lower().split(','):
        token = token.strip()
        name, sep, rest = token.partition(':')
        if sep and name.strip() not in VALUED_ROBOTS_DIRECTIVES:
            agent, token = name.strip(), rest.strip()
        if token in NOINDEX_DIRECTIVES and agent in GOOGLE_ROBOTS_AGENTS:
            return True
    return False


def meta_noindex(doc):
    for meta in doc.iter('meta'):
        name = (meta.get('name') or '').strip().lower()
        if name not in ('robots', 'googlebot'):
            continue
        tokens = {t.strip() for t in (meta.get('content') or '').lower().split(',')}
        if tokens & NOINDEX_DIRECTIVES:
            return True
    return False


def canonical_urls(resp, doc):
    """Distinct canonical URLs from the Link header and <link
    rel=canonical> elements, absolute against the final URL."""
    found = []
    for link in requests.utils.parse_header_links(resp.headers.get('Link', '')):
        if 'canonical' in (link.get('rel') or '').lower().split():
            found.append(urllib.parse.urljoin(resp.url, link['url'].strip()))
    if doc is not None:
        for link in doc.iter('link'):
            rels = (link.get('rel') or '').lower().split()
            if 'canonical' in rels and link.get('href'):
                found.append(link.get('href').strip())
    return list(dict.fromkeys(found))


def parse_html(resp):
    if 'html' not in (resp.headers.get('Content-Type') or 'text/html').lower():
        return None
    try:
        doc = html.fromstring(resp.content)
    except (etree.ParserError, ValueError):
        return None
    doc.make_links_absolute(resp.url, resolve_base_href=True, handle_failures='ignore')
    return doc


def check_url(entry, sitemap_url, robots, max_hops, canonical_form, report):
    target = entry['loc']

    problem = loc_problem(target)
    if problem:
        report.add('error', 'invalid_loc', sitemap_url, target, problem)
        return
    report.urls_checked += 1

    if looks_like_staging(target):
        report.add(
            'error', 'staging_leak', sitemap_url, target,
            'sitemap URL host matches a staging pattern',
        )

    problem = form_problem(target, canonical_form)
    if problem:
        report.add(
            'warning', 'url_form', sitemap_url, target,
            f'{problem}; the site form is {canonical_form}',
        )

    if robots is not None and robots.allows(target, sitemap_url) is False:
        report.add(
            'error', 'robots_disallow', sitemap_url, target,
            'URL is disallowed for Googlebot by robots.txt',
        )

    hops, final, problem = walk_redirects(target)
    if isinstance(problem, tuple):
        where = f' at hop {len(hops)}' if hops else ''
        report.add(
            'unverified', 'url_fetch', sitemap_url, target,
            f'fetch failed{where}: {problem[1]}',
        )
        return

    if len(hops) > max_hops:
        report.add(
            'warning', 'redirect_chain', sitemap_url, target,
            f'{len(hops)} redirect hops; expected at most {max_hops}',
        )

    if problem == 'loop':
        report.add(
            'error', 'redirect_loop', sitemap_url, target,
            f'redirects loop back to {hops[-1][2]}',
        )
        return
    if problem == 'too_many_redirects' or 300 <= final.status_code < 400:
        report.add(
            'error', 'http_status', sitemap_url, target,
            f'unresolved redirect, final status {final.status_code}',
        )
        return
    if final.status_code >= 400:
        report.add(
            'error', 'http_status', sitemap_url, target,
            f'final status {final.status_code}',
        )
        return

    xrobots = final.headers.get('X-Robots-Tag') or ''
    if x_robots_noindex(xrobots):
        report.add(
            'error', 'noindex', sitemap_url, target,
            f'X-Robots-Tag: {xrobots} on a sitemap URL',
        )

    doc = parse_html(final)
    if doc is not None and meta_noindex(doc):
        report.add(
            'error', 'noindex', sitemap_url, target,
            'robots meta tag with noindex on a sitemap URL',
        )

    canonicals = canonical_urls(final, doc)
    if len(canonicals) > 1:
        report.add(
            'warning', 'multiple_canonicals', sitemap_url, target,
            'conflicting canonicals, which Google ignores: '
            + ', '.join(canonicals),
        )
    elif canonicals and not same_url(target, canonicals[0]):
        report.add(
            'warning', 'canonical_mismatch', sitemap_url, target,
            f'sitemap URL does not match canonical: {canonicals[0]}',
        )


# --- Driver ----------------------------------------------------------------

def audit(sitemap_url, args, report, seen, robots=None, depth=0):
    if sitemap_url in seen:
        return
    seen.add(sitemap_url)
    robots = robots or RobotsCache(report)

    raw = fetch_sitemap_bytes(sitemap_url, report)
    if raw is None:
        return
    root = parse_sitemap_xml(raw, sitemap_url, report)
    if root is None:
        return
    report.sitemaps += 1

    entries, is_index = collect_entries(root, sitemap_url, report)
    if len(entries) > MAX_URLS_PER_SITEMAP:
        report.add(
            'error', 'url_count', sitemap_url, None,
            f'{len(entries)} entries exceeds limit of {MAX_URLS_PER_SITEMAP}',
        )
    if not entries and _local(root.tag) in ('urlset', 'sitemapindex'):
        report.add('warning', 'empty_sitemap', sitemap_url, None, 'no entries')

    if is_index:
        if depth > 0:
            report.add(
                'warning', 'nested_sitemap_index', sitemap_url, None,
                'a sitemap index listed by another index; Google does '
                'not follow nested indexes',
            )
        for child in entries:
            problem = loc_problem(child)
            if problem:
                report.add('error', 'invalid_loc', sitemap_url, child, problem)
                continue
            audit(child, args, report, seen, robots, depth + 1)
        return

    report.urls += len(entries)
    check_lastmods(entries, sitemap_url, report)
    for entry in entries[: args.sample]:
        check_url(
            entry,
            sitemap_url,
            robots,
            max_hops=args.max_redirect_hops,
            canonical_form=args.canonical_form,
            report=report,
        )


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
        help='URLs per sitemap to run per-URL checks on (0 skips them)',
    )
    parser.add_argument(
        '--max-redirect-hops', type=non_negative_int, default=1,
        help='Max acceptable redirect hops before a URL is flagged',
    )
    parser.add_argument(
        '--canonical-form',
        choices=['trailing_slash', 'no_trailing_slash', 'any'],
        default='any',
        help='Trailing-slash form every sitemap URL should follow '
             '(default any: not checked)',
    )
    parser.add_argument('--output', help='Write JSON report to this file')
    args = parser.parse_args()

    report = Report()
    audit(args.sitemap, args, report, seen=set())

    if args.output:
        with open(args.output, 'w') as f:
            json.dump(report.to_dict(), f, indent=2)
    else:
        json.dump(report.to_dict(), sys.stdout, indent=2)
        print()

    return report.exit_code()


if __name__ == '__main__':
    sys.exit(main())
