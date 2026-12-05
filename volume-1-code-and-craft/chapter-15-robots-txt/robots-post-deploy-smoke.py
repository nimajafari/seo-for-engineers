#!/usr/bin/env python3
"""
robots-post-deploy-smoke.py

Fetch the live robots.txt from a production origin after deploy and
verify that what is being served matches what was expected. Intended
to run as the final step of a deployment pipeline.

Implements:
  - Reachability (HTTP 200 with a body).
  - Correct Content-Type (text/plain).
  - No redirect chain on the canonical host.
  - No catch-all Disallow: / for Googlebot.
  - Optional content hash match against the build artifact.
  - Optional URL allow/block assertion suite.
  - Optional verification that alternative hosts serve a file that
    lets Googlebot in, or redirect (within Google's 5 hops) to the
    canonical robots.txt.

Exit codes: 0 no error findings, 1 error findings, 2 usage error or
an unreadable assertion suite.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import sys
import urllib.parse
from dataclasses import asdict, dataclass

import requests

THIS_DIR = os.path.dirname(os.path.abspath(__file__))
SPEC = importlib.util.spec_from_file_location(
    'robots_ci_check', os.path.join(THIS_DIR, 'robots-ci-check.py')
)
CI = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CI)

USER_AGENT = 'RobotsPostDeploySmoke/2.0 (+chapter-15-tooling)'
DEFAULT_TIMEOUT = 15
# Google follows at most five redirect hops for robots.txt.
MAX_ROBOTS_REDIRECTS = 5


@dataclass
class Finding:
    severity: str
    check: str
    detail: str


def fetch(url, allow_redirects=False):
    return requests.get(
        url,
        headers={'User-Agent': USER_AGENT},
        timeout=DEFAULT_TIMEOUT,
        allow_redirects=allow_redirects,
    )


def check_canonical_host(url):
    """(findings, body text, body bytes); the body is None when the
    file could not be read."""
    findings = []
    try:
        resp = fetch(url, allow_redirects=False)
    except requests.RequestException as e:
        findings.append(Finding('error', 'reachability', f'fetch failed: {e}'))
        return findings, None, None

    if 300 <= resp.status_code < 400:
        findings.append(Finding(
            'error', 'canonical_redirect',
            f'canonical robots.txt URL returned {resp.status_code}; '
            'the canonical host should serve the file directly',
        ))
        return findings, None, None

    if resp.status_code != 200:
        findings.append(Finding(
            'error', 'status', f'expected 200, got {resp.status_code}',
        ))
        return findings, None, None

    content_type = (resp.headers.get('Content-Type') or '').lower()
    if 'text/plain' not in content_type:
        findings.append(Finding(
            'warning', 'content_type',
            f'expected text/plain, got {content_type or "no Content-Type"}',
        ))

    if not resp.content.strip():
        findings.append(Finding(
            'warning', 'empty_body',
            'robots.txt is empty, which allows every crawler everywhere; '
            'check that the deploy shipped the intended file',
        ))

    # robots.txt is UTF-8 whatever the Content-Type says.
    return findings, CI.decode_robots(resp.content), resp.content


def check_googlebot_not_blocked(parsed_robots, origin, check='googlebot_blocked'):
    findings = []
    test_url = origin.rstrip('/') + '/'
    if not CI.is_allowed(parsed_robots, 'Googlebot', test_url):
        findings.append(Finding(
            'error', check,
            f'robots.txt blocks Googlebot from {test_url}. '
            'This is the catch-all-Disallow failure pattern.',
        ))
    return findings


def check_hash(raw_bytes, expected_hash):
    findings = []
    actual = hashlib.sha256(raw_bytes).hexdigest()
    if actual != expected_hash.strip().lower():
        findings.append(Finding(
            'error', 'hash_mismatch',
            f'expected SHA-256 {expected_hash}, got {actual}',
        ))
    return findings


def check_assertion_suite(parsed_robots, tests):
    return [
        Finding(f.severity, f.check, f.detail)
        for f in CI.run_assertions(parsed_robots, tests)
    ]


def _same_url(a, b):
    def key(url):
        p = urllib.parse.urlsplit(url)
        port = p.port
        if (p.scheme, port) in (('http', 80), ('https', 443)):
            port = None
        return (p.scheme.lower(), (p.hostname or '') + (f':{port}' if port else ''), p.path or '/')
    return key(a) == key(b)


def check_alternative_host(url, canonical_url):
    """An alternative host must either serve a robots.txt that lets
    Googlebot in, or redirect, within five hops, to the canonical
    robots.txt URL."""
    findings = []
    current = url
    hops = []
    for _ in range(MAX_ROBOTS_REDIRECTS + 1):
        try:
            resp = fetch(current, allow_redirects=False)
        except requests.RequestException as e:
            if hops and not _same_url(current, canonical_url):
                findings.append(Finding(
                    'warning', 'alt_host_redirect',
                    f'{url} redirects to {current}, not to {canonical_url}, '
                    f'and that URL could not be fetched: {e}',
                ))
            else:
                findings.append(Finding('warning', 'alt_host_fetch', f'{url} fetch failed: {e}'))
            return findings
        if not (300 <= resp.status_code < 400 and resp.headers.get('Location')):
            break
        current = urllib.parse.urljoin(current, resp.headers['Location'])
        hops.append(current)
    else:
        findings.append(Finding(
            'warning', 'alt_host_redirect',
            f'{url} redirects more than {MAX_ROBOTS_REDIRECTS} times '
            f'({" -> ".join(hops)}); Google stops following',
        ))
        return findings

    if resp.status_code != 200:
        findings.append(Finding(
            'error', 'alt_host_status',
            f'{url} ended at {current} with {resp.status_code}; expected '
            '200 or a redirect to the canonical robots.txt',
        ))
        return findings

    if hops and not _same_url(current, canonical_url):
        findings.append(Finding(
            'warning', 'alt_host_redirect',
            f'{url} redirects to {current}, not to {canonical_url}',
        ))
        return findings

    if not hops:
        parsed = CI.parse_robots(CI.decode_robots(resp.content))
        origin = '/'.join(url.split('/')[:3])
        findings.extend(check_googlebot_not_blocked(parsed, origin, check='alt_host_blocks_googlebot'))
    return findings


def http_url(value):
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise argparse.ArgumentTypeError(f'not an http(s) URL: {value!r}')
    return value


def main():
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        '--robots-url', required=True, type=http_url,
        help='The canonical production robots.txt URL',
    )
    parser.add_argument(
        '--expected-hash',
        help='SHA-256 hash of the expected file body (hex)',
    )
    parser.add_argument(
        '--tests',
        help='YAML or JSON assertion suite (same format as robots-ci-check.py)',
    )
    parser.add_argument(
        '--also-check', action='append', default=[], type=http_url,
        help='Alternative robots.txt URLs to verify (apex, http variant, etc.)',
    )
    parser.add_argument('--output', help='Write JSON report to this file')
    args = parser.parse_args()

    try:
        tests = CI.load_tests(args.tests)
    except CI.InputError as e:
        print(f'error: {e}', file=sys.stderr)
        return 2

    findings = []
    canonical_findings, body, raw_bytes = check_canonical_host(args.robots_url)
    findings.extend(canonical_findings)

    if body is not None:
        parsed = CI.parse_robots(body)
        origin = '/'.join(args.robots_url.split('/')[:3])
        findings.extend(check_googlebot_not_blocked(parsed, origin))

        if args.expected_hash:
            findings.extend(check_hash(raw_bytes, args.expected_hash))

        if tests:
            findings.extend(check_assertion_suite(parsed, tests))

    for alt_url in args.also_check:
        findings.extend(check_alternative_host(alt_url, args.robots_url))

    report = {
        'robots_url': args.robots_url,
        'findings': [asdict(f) for f in findings],
    }
    if args.output:
        with open(args.output, 'w') as f:
            json.dump(report, f, indent=2)
    else:
        json.dump(report, sys.stdout, indent=2)
        print()

    return 1 if any(f.severity == 'error' for f in findings) else 0


if __name__ == '__main__':
    sys.exit(main())
