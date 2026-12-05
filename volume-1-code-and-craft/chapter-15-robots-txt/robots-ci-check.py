#!/usr/bin/env python3
"""
robots-ci-check.py

Validate a robots.txt file against an explicit assertion suite,
using a Python port of Google's open-source parser
(github.com/google/robotstxt, robots.cc).

Implements, as Google's parser does:
  - Line handling: UTF-8 BOM skipped, # comments, CR/LF/CRLF line
    ends, a missing colon accepted, common directive typos accepted.
  - Grouping: consecutive User-agent lines form one group, and a
    group ends only at a User-agent line that follows a rule. Blank
    lines, Sitemap, and unknown lines (Crawl-delay) do not end it.
  - Group selection: the crawler's product token ([A-Za-z_-]+) must
    equal the User-agent value's token, case-insensitively; groups
    for the same token are merged; * is used only when no group
    names the crawler.
  - Rule precedence: the longest matching pattern (in octets,
    counting * and $) wins; Allow wins a tie.
  - Wildcards: * matches any run of characters; $ anchors the end
    of the path only as a pattern's last character.
  - Patterns: non-ASCII octets are percent-encoded and %xx escapes
    upper-cased before matching.

Sanity checks: file size, BOM and encoding, catch-all Disallow,
blocked CSS/JS assets, Crawl-delay for Googlebot, directive typos,
rules outside a group, unsupported noindex directives, and Sitemap
URLs.

Exit codes: 0 no error findings, 1 error findings (pass --strict to
promote warnings to errors), 2 usage error or unreadable input.
"""

import argparse
import json
import re
import sys
import urllib.parse
from dataclasses import asdict, dataclass, field

import requests
import yaml

USER_AGENT = 'RobotsCICheck/2.0 (+chapter-15-tooling)'
DEFAULT_TIMEOUT = 15
# Google stops reading a robots.txt after 500 KiB.
MAX_ROBOTS_BYTES = 500 * 1024
UTF8_BOM = b'\xef\xbb\xbf'

USER_AGENT_TYPOS = ('useragent', 'user agent')
DISALLOW_TYPOS = ('dissallow', 'dissalow', 'disalow', 'diasllow', 'disallaw')
SITEMAP_TYPOS = ('site-map',)
# Directives Google ignores in robots.txt that people expect to work.
UNSUPPORTED_DIRECTIVES = ('noindex', 'nofollow', 'noarchive')

# Paths a Googlebot render typically needs. Each is checked as a URL
# against the Googlebot rules; any that is blocked is reported.
ASSET_PROBES = (
    '/static/app.css',
    '/static/app.js',
    '/assets/app.css',
    '/assets/app.js',
    '/_next/static/chunks/main.js',
    '/_nuxt/app.js',
    '/build/app.js',
    '/app.css',
    '/app.js',
)
CATCH_ALL_PATTERNS = ('/', '/*', '*')


class InputError(Exception):
    """The robots.txt or the assertion suite could not be read."""


@dataclass
class Rule:
    directive: str  # allow, disallow, or crawl-delay
    path: str  # the escaped pattern (the raw value for crawl-delay)
    line: int | None = None

    @property
    def priority(self):
        # Google's LongestMatchRobotsMatchStrategy: the pattern length.
        return len(self.path)


@dataclass
class Group:
    user_agents: list
    rules: list = field(default_factory=list)


@dataclass
class ParsedRobots:
    groups: list = field(default_factory=list)
    sitemaps: list = field(default_factory=list)
    raw_lines: list = field(default_factory=list)
    # (line, kind, text) for lines a strict parser would reject.
    notes: list = field(default_factory=list)


@dataclass
class Finding:
    severity: str
    check: str
    detail: str
    line: int | None = None


# --- Parsing -----------------------------------------------------------------

def split_lines(text):
    """Lines as Google splits them: on CR, LF, or CRLF, after
    skipping a leading BOM."""
    text = text.removeprefix('﻿')
    return re.split(r'\r\n|\r|\n', text)


def escape_pattern(value):
    """Google's MaybeEscapePattern: percent-encode non-ASCII octets
    and upper-case the hex digits of existing %xx escapes."""
    hexdigits = b'0123456789abcdefABCDEF'
    out = []
    raw = value.encode('utf-8', 'surrogateescape')
    i = 0
    while i < len(raw):
        b = raw[i]
        if b == 0x25 and i + 2 < len(raw) and raw[i + 1] in hexdigits and raw[i + 2] in hexdigits:
            out.append('%' + chr(raw[i + 1]).upper() + chr(raw[i + 2]).upper())
            i += 3
            continue
        out.append(f'%{b:02X}' if b & 0x80 else chr(b))
        i += 1
    return ''.join(out)


def key_and_value(line):
    """(key, value, missing_colon) for a directive line, or None.
    Without a colon, whitespace separates the key from the value only
    if the line has exactly two words."""
    line = line.split('#', 1)[0].strip()
    if not line:
        return None
    key, sep, value = line.partition(':')
    missing_colon = False
    if not sep:
        parts = line.split()
        if len(parts) != 2:
            return None
        key, value = parts
        missing_colon = True
    key = key.strip()
    if not key:
        return None
    return key, value.strip(), missing_colon


def key_type(key):
    """(type, typo): type is user-agent, allow, disallow, sitemap, or
    the lowercased key; matching is by prefix, as Google's is."""
    k = key.lower()
    if k.startswith('user-agent'):
        return 'user-agent', False
    if k.startswith(USER_AGENT_TYPOS):
        return 'user-agent', True
    if k.startswith('allow'):
        return 'allow', False
    if k.startswith('disallow'):
        return 'disallow', False
    if k.startswith(DISALLOW_TYPOS):
        return 'disallow', True
    if k.startswith('sitemap'):
        return 'sitemap', False
    if k.startswith(SITEMAP_TYPOS):
        return 'sitemap', True
    return k, False


def parse_robots(text):
    parsed = ParsedRobots()
    parsed.raw_lines = split_lines(text)
    current = None
    group_has_rules = False
    for lineno, raw in enumerate(parsed.raw_lines, start=1):
        kv = key_and_value(raw)
        if kv is None:
            continue
        key, value, missing_colon = kv
        kind, typo = key_type(key)
        if missing_colon:
            parsed.notes.append((lineno, 'missing_colon', raw.strip()))
        if typo:
            parsed.notes.append((lineno, 'directive_typo', key))

        if kind == 'sitemap':
            parsed.sitemaps.append((value, lineno))
        elif kind == 'user-agent':
            if current is None or group_has_rules:
                current = Group(user_agents=[])
                parsed.groups.append(current)
                group_has_rules = False
            current.user_agents.append(value)
        elif kind in ('allow', 'disallow'):
            if current is None:
                parsed.notes.append((lineno, 'rule_before_user_agent', raw.strip()))
                continue
            current.rules.append(Rule(kind, escape_pattern(value), lineno))
            group_has_rules = True
        elif kind == 'crawl-delay':
            if current is not None:
                current.rules.append(Rule('crawl-delay', value, lineno))
        elif kind in UNSUPPORTED_DIRECTIVES:
            parsed.notes.append((lineno, 'unsupported_directive', raw.strip()))
    return parsed


# --- Matching ------------------------------------------------------------------

def product_token(user_agent):
    """The leading run of [A-Za-z_-] characters ("Googlebot/2.1" ->
    "Googlebot"), lowercased."""
    match = re.match(r'[A-Za-z_-]*', user_agent.strip())
    return match.group(0).lower()


def is_global_agent(value):
    # Google also treats "* something" as the global agent.
    return value == '*' or (value.startswith('*') and value[1:2].isspace())


def select_group_for_user_agent(parsed, user_agent):
    """The rules that apply to the crawler, merged across every group
    that names it, or the merged * groups, or None."""
    token = product_token(user_agent)
    specific = [
        g for g in parsed.groups
        if token and any(
            not is_global_agent(v) and product_token(v) == token for v in g.user_agents
        )
    ]
    if specific:
        return Group(user_agents=[token], rules=[r for g in specific for r in g.rules])
    wildcard = [g for g in parsed.groups if any(is_global_agent(v) for v in g.user_agents)]
    if wildcard:
        return Group(user_agents=['*'], rules=[r for g in wildcard for r in g.rules])
    return None


def path_matches(pattern, url_path):
    """Google's Matches(): a prefix match where * matches any run of
    characters and a final $ anchors the end. A $ elsewhere is a
    literal character."""
    anchored = pattern.endswith('$')
    body = pattern[:-1] if anchored else pattern
    regex = '.*'.join(re.escape(part) for part in body.split('*'))
    return re.match(regex + (r'\Z' if anchored else ''), url_path, re.DOTALL) is not None


def path_params_query(url):
    """Google's GetPathParamsQuery: the path, params, and query of a
    URL, without the fragment; always starts with /."""
    start = 2 if url.startswith('//') else 0
    early = min((i for i in (url.find(c, start) for c in '/?;') if i >= 0), default=-1)
    proto = url.find('://', start)
    if early >= 0 and (proto < 0 or early < proto):
        proto = -1
    after = start if proto < 0 else proto + 3
    path_start = min((i for i in (url.find(c, after) for c in '/?;') if i >= 0), default=-1)
    if path_start < 0:
        return '/'
    hash_pos = url.find('#', start)
    if 0 <= hash_pos < path_start:
        return '/'
    end = len(url) if hash_pos < 0 else hash_pos
    path = url[path_start:end]
    return path if path.startswith('/') else '/' + path


def _rule_priority(rule, path):
    """The rule's priority if it matches the path, else -1. An Allow
    for .../index.htm(l) also covers the directory itself."""
    if path_matches(rule.path, path):
        return rule.priority
    if rule.directive == 'allow':
        slash = rule.path.rfind('/')
        if slash >= 0 and rule.path[slash:].startswith('/index.htm'):
            directory = rule.path[: slash + 1] + '$'
            if path_matches(directory, path):
                return len(directory)
    return -1


def is_allowed(parsed, user_agent, url):
    group = select_group_for_user_agent(parsed, user_agent)
    if group is None:
        return True
    path = path_params_query(url)
    best = {'allow': 0, 'disallow': 0}
    for rule in group.rules:
        if rule.directive in best:
            best[rule.directive] = max(best[rule.directive], _rule_priority(rule, path))
    # Empty patterns have priority 0 and never decide anything.
    return not best['disallow'] > best['allow']


# --- Checks ----------------------------------------------------------------------

def _names_googlebot(group):
    return any(product_token(v).startswith('googlebot') for v in group.user_agents)


def run_sanity_checks(parsed, raw_text, allow_catch_all_disallow, raw_bytes=None):
    findings = []

    if raw_bytes is not None and len(raw_bytes) > MAX_ROBOTS_BYTES:
        findings.append(Finding(
            'error', 'file_too_large',
            f'{len(raw_bytes)} bytes; Google ignores everything after '
            f'the first {MAX_ROBOTS_BYTES // 1024} KiB.',
        ))

    if raw_text.startswith('﻿'):
        findings.append(Finding(
            'warning', 'bom',
            'UTF-8 BOM detected at start of file. Google skips it, but '
            'some parsers do not tolerate it. Configure your file '
            'handler to strip BOMs.',
            line=1,
        ))

    if '�' in raw_text:
        findings.append(Finding(
            'warning', 'encoding',
            'The file is not valid UTF-8; rules with invalid bytes may '
            'not match what you intend.',
        ))

    for group in parsed.groups:
        agents = ', '.join(group.user_agents)
        applies = any(is_global_agent(v) for v in group.user_agents) or any(
            product_token(v) == 'googlebot' for v in group.user_agents
        )
        for rule in group.rules:
            if (applies and rule.directive == 'disallow'
                    and rule.path in CATCH_ALL_PATTERNS
                    and not allow_catch_all_disallow):
                findings.append(Finding(
                    'error', 'catch_all_disallow',
                    f'User-agent: {agents} with Disallow: {rule.path} blocks '
                    'those crawlers from the entire site. If this is '
                    'intentional (e.g. for staging), pass '
                    '--allow-catch-all-disallow.',
                    line=rule.line,
                ))

    for group in parsed.groups:
        if not _names_googlebot(group):
            continue
        for rule in group.rules:
            if rule.directive == 'crawl-delay':
                findings.append(Finding(
                    'warning', 'crawl_delay_for_googlebot',
                    f'Crawl-delay: {rule.path} is set for a Googlebot '
                    'user-agent token. Google does not honor Crawl-delay; '
                    'manage crawl rate via Search Console instead.',
                    line=rule.line,
                ))

    blocked = [
        p for p in ASSET_PROBES
        if not is_allowed(parsed, 'Googlebot', 'https://example.invalid' + p)
    ]
    if blocked:
        findings.append(Finding(
            'warning', 'asset_blocked',
            'Googlebot is blocked from typical CSS, JavaScript, or '
            f'framework asset paths ({", ".join(blocked)}), which it '
            'needs to render pages. Verify against the rendering '
            'requirements in Chapter 5.',
        ))

    note_text = {
        'directive_typo': 'Google accepts this misspelling, but other '
                          'crawlers may ignore the line',
        'missing_colon': 'Google accepts a missing colon, but other '
                         'crawlers may ignore the line',
        'rule_before_user_agent': 'a rule before any User-agent line '
                                  'applies to no crawler',
        'unsupported_directive': 'Google does not support this '
                                 'directive in robots.txt; use a robots '
                                 'meta tag or X-Robots-Tag header',
    }
    for lineno, kind, text in parsed.notes:
        findings.append(Finding('warning', kind, f'{text!r}: {note_text[kind]}.', line=lineno))

    for sitemap, lineno in parsed.sitemaps:
        parts = urllib.parse.urlsplit(sitemap)
        if parts.scheme not in ('http', 'https') or not parts.netloc:
            findings.append(Finding(
                'error', 'sitemap_not_absolute',
                f'Sitemap: {sitemap} is not an absolute URL. '
                'The Sitemap directive requires an absolute URL.',
                line=lineno,
            ))

    return findings


def run_assertions(parsed, tests):
    findings = []
    for entry in tests.get('allowed') or []:
        ua, url = entry['user_agent'], entry['url']
        if not is_allowed(parsed, ua, url):
            findings.append(Finding(
                'error', 'assertion_allowed',
                f'{ua} should be ALLOWED to fetch {url} but the file blocks it.',
            ))
    for entry in tests.get('blocked') or []:
        ua, url = entry['user_agent'], entry['url']
        if is_allowed(parsed, ua, url):
            findings.append(Finding(
                'error', 'assertion_blocked',
                f'{ua} should be BLOCKED from {url} but the file allows it.',
            ))
    return findings


# --- Input -------------------------------------------------------------------------

def decode_robots(raw_bytes):
    """Decode as UTF-8 (Google reads the bytes as UTF-8), replacing
    invalid sequences so the sanity checks can report them."""
    return raw_bytes.decode('utf-8', errors='replace')


def fetch_robots_bytes(url):
    try:
        resp = requests.get(
            url, headers={'User-Agent': USER_AGENT}, timeout=DEFAULT_TIMEOUT,
        )
    except requests.RequestException as e:
        raise InputError(f'could not fetch {url}: {e}') from e
    if resp.status_code != 200:
        raise InputError(f'{url} returned HTTP {resp.status_code}')
    return resp.content


def load_robots_bytes(args):
    if args.robots:
        try:
            with open(args.robots, 'rb') as f:
                return f.read()
        except OSError as e:
            raise InputError(f'could not read {args.robots}: {e}') from e
    return fetch_robots_bytes(args.robots_url)


def load_robots(args):
    return decode_robots(load_robots_bytes(args))


def validate_tests(tests, source='the assertion suite'):
    if not isinstance(tests, dict):
        raise InputError(f'{source} must be a mapping with "allowed" and/or "blocked" lists')
    unknown = set(tests) - {'allowed', 'blocked'}
    if unknown:
        raise InputError(f'{source} has unknown keys: {", ".join(sorted(unknown))}')
    for key in ('allowed', 'blocked'):
        entries = tests.get(key) or []
        if not isinstance(entries, list):
            raise InputError(f'{source}: "{key}" must be a list')
        for i, entry in enumerate(entries):
            if not (isinstance(entry, dict)
                    and isinstance(entry.get('user_agent'), str) and entry['user_agent'].strip()
                    and isinstance(entry.get('url'), str) and entry['url'].strip()):
                raise InputError(
                    f'{source}: {key}[{i}] needs non-empty "user_agent" and "url" strings'
                )
    return tests


def load_tests(path):
    if path is None:
        return None
    try:
        with open(path, encoding='utf-8-sig') as f:
            text = f.read()
        tests = json.loads(text) if path.endswith('.json') else yaml.safe_load(text)
    except (OSError, UnicodeDecodeError, ValueError, yaml.YAMLError) as e:
        raise InputError(f'could not read {path}: {e}') from e
    return validate_tests(tests, path)


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--robots', help='Local robots.txt file path')
    source.add_argument('--robots-url', help='Live robots.txt URL')
    parser.add_argument('--tests', help='YAML or JSON assertion suite')
    parser.add_argument(
        '--strict', action='store_true',
        help='Promote warnings to errors',
    )
    parser.add_argument(
        '--allow-catch-all-disallow', action='store_true',
        help='Skip the catch-all Disallow: / check (use on staging)',
    )
    parser.add_argument('--output', help='Write JSON report to this file')
    args = parser.parse_args()

    try:
        raw_bytes = load_robots_bytes(args)
        tests = load_tests(args.tests)
    except InputError as e:
        print(f'error: {e}', file=sys.stderr)
        return 2

    raw_text = decode_robots(raw_bytes)
    parsed = parse_robots(raw_text)

    findings = run_sanity_checks(
        parsed, raw_text, args.allow_catch_all_disallow, raw_bytes=raw_bytes,
    )
    if tests:
        findings.extend(run_assertions(parsed, tests))

    if args.strict:
        findings = [
            Finding('error', f.check, f.detail, f.line) if f.severity == 'warning' else f
            for f in findings
        ]

    report = {'findings': [asdict(f) for f in findings]}
    if args.output:
        with open(args.output, 'w') as f:
            json.dump(report, f, indent=2)
    else:
        json.dump(report, sys.stdout, indent=2)
        print()

    return 1 if any(f.severity == 'error' for f in findings) else 0


if __name__ == '__main__':
    sys.exit(main())
