"""
google_robots.py

robots.txt matching with Google's semantics, for the Chapter 17
checks. A trimmed port of the parser in Chapter 15's
robots-ci-check.py (itself a port of github.com/google/robotstxt),
without the sanity checks.

Python's urllib.robotparser is not a substitute. Before Python 3.14
it ignores * and $ wildcards and lets the first matching rule win,
so a facet rule like `Disallow: /*?*sessionid=` never matches; and in
every version it applies `User-agent: Google` to Googlebot and lets a
leading BOM hide the first group.

Semantics:
  - A leading UTF-8 BOM is skipped.
  - A group ends only at a user-agent line that follows a rule, so
    consecutive user-agent lines share one group.
  - The crawler's product token must equal the user-agent value's
    token ("Googlebot" does not match "Google" or "Googlebot-Image");
    groups naming it are merged, otherwise the * groups are.
  - The longest matching pattern wins; Allow wins a tie. * matches
    any run of characters; a final $ anchors the end of the URL.
"""

import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field

USER_AGENT = 'FacetRobotsCheck/2.0 (+chapter-17-tooling)'
DEFAULT_TIMEOUT = 15


@dataclass
class Rule:
    directive: str  # allow or disallow
    path: str  # the escaped pattern


@dataclass
class Group:
    user_agents: list
    rules: list = field(default_factory=list)


def split_lines(text):
    """Lines as Google splits them: on CR, LF, or CRLF, after
    skipping a leading BOM."""
    return re.split(r'\r\n|\r|\n', text.removeprefix('﻿'))


def escape_pattern(value):
    """Percent-encode non-ASCII octets and upper-case the hex digits
    of existing %xx escapes, as Google does to every pattern."""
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


def _key_and_value(line):
    line = line.split('#', 1)[0].strip()
    if not line:
        return None
    key, sep, value = line.partition(':')
    if not sep:
        # Google accepts a missing colon when the line has two words.
        parts = line.split()
        if len(parts) != 2:
            return None
        key, value = parts
    key = key.strip()
    return (key, value.strip()) if key else None


def _key_type(key):
    """Google matches directive names by prefix and accepts common typos."""
    k = key.lower()
    if k.startswith(('user-agent', 'useragent', 'user agent')):
        return 'user-agent'
    if k.startswith('allow'):
        return 'allow'
    if k.startswith(('disallow', 'dissallow', 'dissalow', 'disalow', 'diasllow', 'disallaw')):
        return 'disallow'
    return k


def parse_robots(text):
    """Return the list of groups in a robots.txt body."""
    groups = []
    current = None
    group_has_rules = False
    for raw in split_lines(text):
        kv = _key_and_value(raw)
        if kv is None:
            continue
        key, value = kv
        kind = _key_type(key)
        if kind == 'user-agent':
            if current is None or group_has_rules:
                current = Group(user_agents=[])
                groups.append(current)
                group_has_rules = False
            current.user_agents.append(value)
        elif kind in ('allow', 'disallow') and current is not None:
            current.rules.append(Rule(kind, escape_pattern(value)))
            group_has_rules = True
    return groups


def product_token(user_agent):
    """The leading run of [A-Za-z_-] ("Googlebot/2.1" -> "googlebot")."""
    return re.match(r'[A-Za-z_-]*', user_agent.strip()).group(0).lower()


def _is_global_agent(value):
    return value == '*' or (value.startswith('*') and value[1:2].isspace())


def select_rules(groups, user_agent):
    """The rules that apply to the crawler, or None if no group does."""
    token = product_token(user_agent)
    specific = [
        g for g in groups
        if token and any(
            not _is_global_agent(v) and product_token(v) == token for v in g.user_agents
        )
    ]
    if specific:
        return [r for g in specific for r in g.rules]
    wildcard = [g for g in groups if any(_is_global_agent(v) for v in g.user_agents)]
    if wildcard:
        return [r for g in wildcard for r in g.rules]
    return None


def path_matches(pattern, url_path):
    """Prefix match where * matches any run of characters and a final
    $ anchors the end. A $ elsewhere is a literal character."""
    anchored = pattern.endswith('$')
    body = pattern[:-1] if anchored else pattern
    regex = '.*'.join(re.escape(part) for part in body.split('*'))
    return re.match(regex + (r'\Z' if anchored else ''), url_path, re.DOTALL) is not None


def path_params_query(url):
    """The path, params and query of a URL, without the fragment;
    always starts with / (Google's GetPathParamsQuery)."""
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
    if path_matches(rule.path, path):
        return len(rule.path)
    # An Allow for .../index.htm(l) also covers the directory itself.
    if rule.directive == 'allow':
        slash = rule.path.rfind('/')
        if slash >= 0 and rule.path[slash:].startswith('/index.htm'):
            directory = rule.path[: slash + 1] + '$'
            if path_matches(directory, path):
                return len(directory)
    return -1


class RobotsTxt:
    """A parsed robots.txt with urllib.robotparser's can_fetch()."""

    def __init__(self, text):
        self.groups = parse_robots(text)

    def can_fetch(self, user_agent, url):
        rules = select_rules(self.groups, user_agent)
        if rules is None:
            return True
        path = path_params_query(url)
        best = {'allow': 0, 'disallow': 0}
        for rule in rules:
            best[rule.directive] = max(best[rule.directive], _rule_priority(rule, path))
        # Empty patterns have priority 0 and never decide anything.
        return not best['disallow'] > best['allow']


class RobotsUnavailable(Exception):
    """robots.txt could not be read, so nothing can be verified."""


def _ssl_context():
    import ssl
    try:
        import certifi
    except ImportError:
        return ssl.create_default_context()
    return ssl.create_default_context(cafile=certifi.where())


def load_robots(source):
    """Load robots.txt from an http(s) URL or a local file.

    As Google does, a 4xx response other than 429 means there are no
    rules (an empty file). A 5xx, a 429, or a network error raises
    RobotsUnavailable: Google then treats the whole site as
    disallowed, and a check cannot say which rules will apply.
    """
    if urllib.parse.urlsplit(source).scheme not in ('http', 'https'):
        try:
            with open(source, 'rb') as f:
                return RobotsTxt(f.read().decode('utf-8', errors='replace'))
        except OSError as e:
            raise RobotsUnavailable(f'cannot read {source}: {e}') from e

    req = urllib.request.Request(source, headers={'User-Agent': USER_AGENT})
    try:
        context = _ssl_context() if source.startswith('https:') else None
        with urllib.request.urlopen(req, timeout=DEFAULT_TIMEOUT, context=context) as resp:
            return RobotsTxt(resp.read().decode('utf-8', errors='replace'))
    except urllib.error.HTTPError as e:
        if 400 <= e.code < 500 and e.code != 429:
            return RobotsTxt('')
        raise RobotsUnavailable(f'{source} returned HTTP {e.code}') from e
    except (urllib.error.URLError, OSError) as e:
        raise RobotsUnavailable(f'cannot fetch {source}: {e}') from e
