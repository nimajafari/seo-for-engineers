#!/usr/bin/env python3
"""
headless_seo_audit.py

The Chapter 19 diagnostics checklist as a runnable script.
Fetches a URL with a configurable user agent and asserts the SEO
properties the chapter requires: status code, robots directives
(X-Robots-Tag and meta robots), server-rendered body text, head
tags, JSON-LD validity, and OG metadata.

Exit status: 0 when all assertions pass, 1 when any fails, 2 on a
usage error or when a URL cannot be fetched.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass, field
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

DEFAULT_USER_AGENT = (
    'Mozilla/5.0 (compatible; HeadlessSeoAudit/1.1; '
    '+chapter-19-tooling)'
)
GOOGLEBOT_USER_AGENT = (
    'Mozilla/5.0 (compatible; Googlebot/2.1; '
    '+http://www.google.com/bot.html)'
)

# Visible text a server-rendered page should carry. A client-side
# rendering shell can be kilobytes of HTML (script tags, inline
# state) with no text at all, so the check counts text, not bytes.
DEFAULT_MIN_TEXT_CHARS = 100

# Permanent redirects: Next.js and other frameworks emit 308 for
# `permanent: true`; Google treats 301 and 308 alike.
PERMANENT_REDIRECTS = (301, 308)

# Robots directives whose value contains a colon, so "name: value"
# is not a user-agent prefix.
_VALUED_DIRECTIVES = {
    'max-snippet', 'max-image-preview', 'max-video-preview',
    'unavailable_after',
}
_NOINDEX = {'noindex', 'none'}


@dataclass
class Assertion:
    name: str
    expected: str
    observed: str
    passed: bool


@dataclass
class AuditResult:
    url: str
    status_code: int
    assertions: list[Assertion] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return all(a.passed for a in self.assertions)


def robots_directives(values: list[str], agent: str = 'googlebot') -> set[str]:
    """Return the lowercased directives in robots values (X-Robots-Tag
    header lines or meta content) that apply to agent: the unscoped
    ones and those prefixed with "agent:". Within one value, a
    user-agent prefix applies to the directives after it."""
    applicable: set[str] = set()
    for value in values:
        scope = None
        for raw_token in value.split(','):
            directive = raw_token.strip().lower()
            if not directive:
                continue
            name, sep, rest = directive.partition(':')
            if sep and name.strip() not in _VALUED_DIRECTIVES:
                scope = name.strip()
                directive = rest.strip()
                if not directive:
                    continue
            if scope in (None, agent):
                applicable.add(directive.split(':', 1)[0].strip())
    return applicable


def _header_lines(response: requests.Response, name: str) -> list[str]:
    """Each occurrence of a header separately (requests joins repeats
    with ", ", which loses where a user-agent prefix ends)."""
    raw = getattr(response, 'raw', None)
    headers = getattr(raw, 'headers', None)
    if headers is not None and hasattr(headers, 'getlist'):
        return list(headers.getlist(name))
    value = response.headers.get(name)
    return [value] if value else []


def _visible_text(soup: BeautifulSoup) -> str:
    body = soup.body or soup
    for tag in body.find_all(['script', 'style', 'noscript', 'template']):
        tag.decompose()
    return ' '.join(body.get_text(' ').split())


def audit_url(
    url: str,
    user_agent: str = DEFAULT_USER_AGENT,
    expect_status: int | tuple[int, ...] = 200,
    expect_redirect_to: str | None = None,
    min_text_chars: int = DEFAULT_MIN_TEXT_CHARS,
    timeout: float = 15,
) -> AuditResult:
    expected = ((expect_status,) if isinstance(expect_status, int)
                else tuple(expect_status))
    with requests.Session() as session:
        session.headers.update({'User-Agent': user_agent})
        response = session.get(url, allow_redirects=False, timeout=timeout)
    result = AuditResult(url=url, status_code=response.status_code)

    # 1. Status code matches expectation.
    result.assertions.append(Assertion(
        name='status_code',
        expected=' or '.join(map(str, expected)),
        observed=str(response.status_code),
        passed=response.status_code in expected,
    ))

    # If we expected a redirect, verify the Location header.
    if expect_redirect_to is not None:
        location = response.headers.get('Location', '')
        resolved = urljoin(url, location) if location else '(no Location)'
        target = urljoin(url, expect_redirect_to)
        result.assertions.append(Assertion(
            name='redirect_target',
            expected=target,
            observed=resolved,
            passed=resolved.rstrip('/') == target.rstrip('/'),
        ))
        return result

    # For non-200 expected (e.g. 404, 410), the remaining body
    # assertions don't apply.
    if 200 not in expected:
        return result

    soup = BeautifulSoup(response.content, 'html.parser')

    # 2. Robots directives for Googlebot: X-Robots-Tag and meta robots.
    header_values = _header_lines(response, 'X-Robots-Tag')
    header_noindex = robots_directives(header_values) & _NOINDEX
    result.assertions.append(Assertion(
        name='x_robots_tag_not_noindex',
        expected='no "noindex" or "none" for Googlebot',
        observed=' | '.join(header_values) or '(absent)',
        passed=not header_noindex,
    ))
    meta_values = [
        tag.get('content', '')
        for tag in soup.find_all('meta')
        if (tag.get('name') or '').strip().lower() in ('robots', 'googlebot')
    ]
    meta_noindex = robots_directives(meta_values) & _NOINDEX
    result.assertions.append(Assertion(
        name='meta_robots_not_noindex',
        expected='no "noindex" or "none" in meta robots/googlebot',
        observed=' | '.join(meta_values) or '(absent)',
        passed=not meta_noindex,
    ))

    # 3. Server-rendered text, not a client-side rendering shell.
    text = _visible_text(BeautifulSoup(response.content, 'html.parser'))
    result.assertions.append(Assertion(
        name='non_empty_body',
        expected=f'>= {min_text_chars} chars of visible text',
        observed=f'{len(text)} chars',
        passed=len(text) >= min_text_chars,
    ))

    # 4. <title> tag present and non-empty.
    title_tag = soup.find('title')
    title_text = title_tag.get_text().strip() if title_tag else ''
    result.assertions.append(Assertion(
        name='title_tag',
        expected='non-empty <title>',
        observed=title_text[:60] if title_text else '(missing or empty)',
        passed=bool(title_text),
    ))

    # 5. <meta name="description"> present.
    meta_desc = soup.find('meta', attrs={'name': 'description'})
    desc_content = (meta_desc.get('content') or '').strip() if meta_desc else ''
    result.assertions.append(Assertion(
        name='meta_description',
        expected='non-empty meta description',
        observed=desc_content[:60] if desc_content else '(missing or empty)',
        passed=bool(desc_content),
    ))

    # 6. Exactly one <link rel="canonical">, an absolute URL. Google
    # ignores conflicting canonicals altogether.
    canonical_tags = soup.find_all('link', rel='canonical')
    hrefs = [(t.get('href') or '').strip() for t in canonical_tags]
    if len(hrefs) > 1:
        observed = f'{len(hrefs)} tags: ' + ', '.join(hrefs)
    else:
        observed = hrefs[0] if hrefs and hrefs[0] else '(missing)'
    result.assertions.append(Assertion(
        name='canonical_tag',
        expected='one absolute URL in <link rel="canonical">',
        observed=observed,
        passed=len(hrefs) == 1 and _is_valid_absolute_url(hrefs[0]),
    ))

    # 7. At least one JSON-LD <script> block.
    jsonld_scripts = soup.find_all(
        'script', attrs={'type': 'application/ld+json'}
    )
    result.assertions.append(Assertion(
        name='jsonld_present',
        expected='at least one <script type="application/ld+json">',
        observed=f'{len(jsonld_scripts)} block(s)',
        passed=len(jsonld_scripts) > 0,
    ))

    # 8. All JSON-LD blocks parse as valid JSON.
    if jsonld_scripts:
        invalid_blocks = []
        for i, script in enumerate(jsonld_scripts):
            try:
                json.loads(script.string or '')
            except (json.JSONDecodeError, TypeError):
                invalid_blocks.append(i)
        result.assertions.append(Assertion(
            name='jsonld_parses',
            expected='all JSON-LD blocks valid JSON',
            observed=(
                'all valid'
                if not invalid_blocks
                else f'invalid blocks at index {invalid_blocks}'
            ),
            passed=not invalid_blocks,
        ))

    # 9, 10, 11. OG title, description, image.
    for og_field in ('og:title', 'og:description', 'og:image'):
        tag = soup.find('meta', attrs={'property': og_field})
        content = (tag.get('content') or '').strip() if tag else ''
        result.assertions.append(Assertion(
            name=f'meta_{og_field.replace(":", "_")}',
            expected=f'non-empty {og_field}',
            observed=content[:60] if content else '(missing)',
            passed=bool(content),
        ))

    return result


def _is_valid_absolute_url(s: str) -> bool:
    if not s:
        return False
    try:
        parsed = urlparse(s)
        return parsed.scheme in ('http', 'https') and bool(parsed.netloc)
    except ValueError:
        return False


def format_text(result: AuditResult) -> str:
    lines = [f'\n{result.url}', '=' * 80]
    for a in result.assertions:
        mark = '✓' if a.passed else '✗'
        lines.append(f'  {mark} {a.name:30s} {a.observed}')
    if result.passed:
        lines.append('\n  ALL ASSERTIONS PASSED')
    else:
        fail_count = sum(1 for a in result.assertions if not a.passed)
        lines.append(
            f'\n  {fail_count} of {len(result.assertions)} assertions FAILED'
        )
    return '\n'.join(lines)


def result_dict(result: AuditResult) -> dict:
    return {
        'url': result.url,
        'status_code': result.status_code,
        'passed': result.passed,
        'assertions': [asdict(a) for a in result.assertions],
    }


def format_json(result: AuditResult) -> str:
    return json.dumps(result_dict(result), indent=2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('url', nargs='?',
                        help='URL to audit (omit with --batch)')
    parser.add_argument('--batch', action='store_true',
                        help='Read URLs from stdin, one per line')
    parser.add_argument('--user-agent', default=DEFAULT_USER_AGENT,
                        help='User-Agent header (default: HeadlessSeoAudit)')
    parser.add_argument('--googlebot', action='store_true',
                        help='Use the Googlebot user agent')
    expect = parser.add_mutually_exclusive_group()
    expect.add_argument('--expect-404', action='store_true',
                        help='Assert URL returns 404 (for deleted content)')
    expect.add_argument('--expect-410', action='store_true',
                        help='Assert URL returns 410 (for content removed '
                             'on purpose)')
    expect.add_argument('--expect-301', metavar='TARGET',
                        help='Assert URL permanently redirects (301 or 308) '
                             'to TARGET (absolute, or relative to the URL)')
    parser.add_argument('--base-url',
                        help='Prefix relative URLs with this base')
    parser.add_argument('--min-text-chars', type=int,
                        default=DEFAULT_MIN_TEXT_CHARS,
                        help='Visible text a 200 page must carry '
                             f'(default {DEFAULT_MIN_TEXT_CHARS})')
    parser.add_argument('--timeout', type=float, default=15,
                        help='Per-request timeout in seconds (default 15)')
    parser.add_argument('--json', action='store_true',
                        help='Emit JSON: one object for a single URL, an '
                             'array with --batch')
    args = parser.parse_args(argv)

    if args.googlebot:
        args.user_agent = GOOGLEBOT_USER_AGENT

    expect_status: tuple[int, ...] = (200,)
    expect_redirect_to = None
    if args.expect_404:
        expect_status = (404,)
    elif args.expect_410:
        expect_status = (410,)
    elif args.expect_301:
        expect_status = PERMANENT_REDIRECTS
        expect_redirect_to = args.expect_301

    urls: list[str] = []
    if args.batch:
        urls = [line.strip() for line in sys.stdin
                if line.strip() and not line.strip().startswith('#')]
        if not urls:
            parser.print_usage(sys.stderr)
            sys.stderr.write('error: --batch read no URLs from stdin\n')
            return 2
    elif args.url:
        urls.append(args.url)
    else:
        parser.print_usage(sys.stderr)
        sys.stderr.write('error: provide a URL or use --batch\n')
        return 2

    if args.base_url:
        base = args.base_url if args.base_url.endswith('/') else args.base_url + '/'
        urls = [
            u if u.startswith(('http://', 'https://'))
            else urljoin(base, u.lstrip('/'))
            for u in urls
        ]

    failed = errored = False
    outputs: list[dict] = []
    for url in urls:
        try:
            result = audit_url(
                url,
                user_agent=args.user_agent,
                expect_status=expect_status,
                expect_redirect_to=expect_redirect_to,
                min_text_chars=args.min_text_chars,
                timeout=args.timeout,
            )
        except (requests.RequestException, ValueError) as e:
            sys.stderr.write(f'\nerror fetching {url}: {e}\n')
            errored = True
            outputs.append({'url': url, 'error': str(e), 'passed': False})
            continue

        failed = failed or not result.passed
        if args.json:
            outputs.append(result_dict(result))
        else:
            print(format_text(result))

    if args.json:
        payload = outputs if args.batch else outputs[0]
        print(json.dumps(payload, indent=2))

    if errored:
        return 2
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
