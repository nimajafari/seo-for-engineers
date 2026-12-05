"""
Unit tests for robots-ci-check.py.

Exercises the parser, the group-selection / same-token merge rules,
path matching, sanity checks, and the assertion-suite runner against
hand-crafted robots.txt fragments that target each rule.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

THIS_DIR = Path(__file__).resolve().parent
CHAPTER_DIR = THIS_DIR.parent


def _load_ci_module():
    spec = importlib.util.spec_from_file_location(
        'robots_ci_check', CHAPTER_DIR / 'robots-ci-check.py'
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CI = _load_ci_module()


SHIPPING_ROBOTS = """\
User-agent: *
Disallow: /admin/
Disallow: /cart
Disallow: /account/
Disallow: /search

User-agent: Googlebot
Disallow: /admin/
Disallow: /cart
Disallow: /account/
Disallow: /search

User-agent: Googlebot-Image
Allow: /images/

Sitemap: https://www.example.com/sitemap.xml
"""


# ----- Parsing -----------------------------------------------------------


def test_parser_collects_groups_and_sitemaps():
    parsed = CI.parse_robots(SHIPPING_ROBOTS)
    assert len(parsed.groups) == 3
    assert parsed.groups[0].user_agents == ['*']
    assert parsed.groups[1].user_agents == ['Googlebot']
    assert parsed.groups[2].user_agents == ['Googlebot-Image']
    assert parsed.sitemaps == [
        ('https://www.example.com/sitemap.xml', len(SHIPPING_ROBOTS.splitlines())),
    ]


def test_parser_strips_comments_and_blank_lines():
    text = """\
# top-level comment
User-agent: Googlebot   # inline
Disallow: /admin/  # trailing
"""
    parsed = CI.parse_robots(text)
    assert len(parsed.groups) == 1
    assert parsed.groups[0].user_agents == ['Googlebot']
    assert parsed.groups[0].rules[0].path == '/admin/'


def test_parser_treats_blank_line_as_group_terminator():
    text = """\
User-agent: A
Disallow: /a

User-agent: B
Disallow: /b
"""
    parsed = CI.parse_robots(text)
    assert [g.user_agents for g in parsed.groups] == [['A'], ['B']]


def test_parser_accepts_multiple_user_agents_in_one_group():
    text = """\
User-agent: A
User-agent: B
Disallow: /shared
"""
    parsed = CI.parse_robots(text)
    assert len(parsed.groups) == 1
    assert parsed.groups[0].user_agents == ['A', 'B']
    assert len(parsed.groups[0].rules) == 1


# ----- Path matching -----------------------------------------------------


@pytest.mark.parametrize(
    'pattern,url_path,expected',
    [
        ('/admin/', '/admin/', True),
        ('/admin/', '/admin/users', True),
        ('/admin/', '/administration', False),
        ('/cart', '/cart', True),
        ('/cart', '/cart/checkout', True),
        ('/*.pdf$', '/files/report.pdf', True),
        ('/*.pdf$', '/files/report.pdf?v=1', False),
        ('/search', '/search?q=anything', True),
    ],
)
def test_path_matches(pattern, url_path, expected):
    assert CI.path_matches(pattern, url_path) is expected


# ----- Group selection and same-token merge ------------------------------


def test_googlebot_picks_googlebot_group_over_wildcard():
    parsed = CI.parse_robots(SHIPPING_ROBOTS)
    group = CI.select_group_for_user_agent(parsed, 'Googlebot')
    assert group is not None
    assert group.user_agents == ['googlebot']


def test_unknown_user_agent_falls_back_to_wildcard():
    parsed = CI.parse_robots(SHIPPING_ROBOTS)
    group = CI.select_group_for_user_agent(parsed, 'AcmeBot')
    assert group is not None
    assert group.user_agents == ['*']


def test_same_token_merge_across_multiple_groups():
    """
    Regression: when the winning group contains multiple User-agent
    tokens, the merge step must use the matched token, not the first
    token. Without the fix, group 2's rule was silently dropped.
    """
    text = """\
User-agent: Mediapartners-Google
User-agent: Googlebot
Disallow: /a

User-agent: Googlebot
Disallow: /b
"""
    parsed = CI.parse_robots(text)
    assert CI.is_allowed(parsed, 'Googlebot', 'https://x/a') is False
    assert CI.is_allowed(parsed, 'Googlebot', 'https://x/b') is False
    assert CI.is_allowed(parsed, 'Googlebot', 'https://x/c') is True


def test_multiple_wildcard_groups_are_merged():
    text = """\
User-agent: *
Disallow: /a

User-agent: *
Disallow: /b
"""
    parsed = CI.parse_robots(text)
    assert CI.is_allowed(parsed, 'AcmeBot', 'https://x/a') is False
    assert CI.is_allowed(parsed, 'AcmeBot', 'https://x/b') is False
    assert CI.is_allowed(parsed, 'AcmeBot', 'https://x/c') is True


# ----- Allow / Disallow precedence ---------------------------------------


def test_allow_wins_over_disallow_at_equal_specificity():
    text = """\
User-agent: *
Disallow: /admin
Allow: /admin
"""
    parsed = CI.parse_robots(text)
    assert CI.is_allowed(parsed, 'AcmeBot', 'https://x/admin') is True


def test_longer_disallow_beats_shorter_allow():
    text = """\
User-agent: *
Allow: /
Disallow: /admin/
"""
    parsed = CI.parse_robots(text)
    assert CI.is_allowed(parsed, 'AcmeBot', 'https://x/admin/users') is False
    assert CI.is_allowed(parsed, 'AcmeBot', 'https://x/products/') is True


def test_empty_disallow_is_a_noop():
    text = """\
User-agent: *
Disallow:
"""
    parsed = CI.parse_robots(text)
    assert CI.is_allowed(parsed, 'AcmeBot', 'https://x/anything') is True


# ----- Sanity checks -----------------------------------------------------


def test_catch_all_disallow_detected():
    text = "User-agent: *\nDisallow: /\n"
    parsed = CI.parse_robots(text)
    findings = CI.run_sanity_checks(parsed, text, allow_catch_all_disallow=False)
    assert any(f.check == 'catch_all_disallow' for f in findings)


def test_catch_all_disallow_opt_in_suppresses_finding():
    text = "User-agent: *\nDisallow: /\n"
    parsed = CI.parse_robots(text)
    findings = CI.run_sanity_checks(parsed, text, allow_catch_all_disallow=True)
    assert not any(f.check == 'catch_all_disallow' for f in findings)


def test_bom_detected_as_warning():
    text = "﻿User-agent: *\nDisallow: /admin/\n"
    parsed = CI.parse_robots(text)
    findings = CI.run_sanity_checks(parsed, text, allow_catch_all_disallow=False)
    assert any(f.severity == 'warning' and f.check == 'bom' for f in findings)


def test_crawl_delay_for_googlebot_warns():
    text = "User-agent: Googlebot\nCrawl-delay: 5\n"
    parsed = CI.parse_robots(text)
    findings = CI.run_sanity_checks(parsed, text, allow_catch_all_disallow=False)
    assert any(f.check == 'crawl_delay_for_googlebot' for f in findings)


def test_asset_block_warning_fires_on_static_path():
    text = "User-agent: Googlebot\nDisallow: /static/\n"
    parsed = CI.parse_robots(text)
    findings = CI.run_sanity_checks(parsed, text, allow_catch_all_disallow=False)
    assert any(f.check == 'asset_blocked' for f in findings)


def test_relative_sitemap_directive_is_error():
    text = "User-agent: *\nDisallow:\nSitemap: /sitemap.xml\n"
    parsed = CI.parse_robots(text)
    findings = CI.run_sanity_checks(parsed, text, allow_catch_all_disallow=False)
    assert any(
        f.check == 'sitemap_not_absolute' and f.severity == 'error'
        for f in findings
    )


# ----- Assertion suite integration ---------------------------------------


def test_shipping_assertion_suite_passes_against_shipping_robots():
    """
    The shipping tests/robots-tests.yaml describes the canonical
    chapter-15 robots.txt. Against a SHIPPING_ROBOTS fragment with the
    same coverage, every assertion should pass.
    """
    parsed = CI.parse_robots(SHIPPING_ROBOTS)
    tests = CI.load_tests(str(CHAPTER_DIR / 'tests' / 'robots-tests.yaml'))
    findings = CI.run_assertions(parsed, tests)
    assert findings == []


def test_assertion_failure_surfaces_as_error():
    parsed = CI.parse_robots("User-agent: *\nDisallow: /admin/\n")
    tests = {
        'allowed': [{'user_agent': 'Googlebot', 'url': 'https://x/admin/page'}],
        'blocked': [],
    }
    findings = CI.run_assertions(parsed, tests)
    assert len(findings) == 1
    assert findings[0].severity == 'error'
    assert findings[0].check == 'assertion_allowed'


# ----- Conformance with Google's parser ------------------------------------
#
# Each case's expected answer is what Google's `robots` binary
# (github.com/google/robotstxt) returns. test_google_binary_agrees
# re-checks them when the binary is on PATH or in $ROBOTS_BIN.

GOOGLE_CASES = [
    # (id, robots.txt, user agent, URL, allowed)
    ('new-group-without-blank-line',
     'User-agent: Googlebot\nDisallow: /private\nUser-agent: Bingbot\nDisallow: /\n',
     'Googlebot', 'https://e.com/page', True),
    ('blank-line-inside-group',
     'User-agent: Googlebot\n\nUser-agent: Bingbot\nDisallow: /x\n',
     'Googlebot', 'https://e.com/x', False),
    ('crawl-delay-does-not-end-group',
     'User-agent: Googlebot\nCrawl-delay: 5\nUser-agent: Bingbot\nDisallow: /\n',
     'Googlebot', 'https://e.com/a', False),
    ('sitemap-does-not-end-group',
     'User-agent: a\nSitemap: https://e.com/s.xml\nUser-agent: Googlebot\nDisallow: /x\n',
     'a', 'https://e.com/x', False),
    ('no-substring-agent-match', 'User-agent: bot\nDisallow: /\n',
     'Googlebot', 'https://e.com/a', True),
    ('agent-version-ignored', 'User-agent: Googlebot/2.1\nDisallow: /\n',
     'Googlebot', 'https://e.com/a', False),
    ('no-fallback-to-googlebot-group', 'User-agent: Googlebot\nDisallow: /img\n',
     'Googlebot-Image', 'https://e.com/img/a.jpg', True),
    ('star-with-trailing-text', 'User-agent: * extra\nDisallow: /x\n',
     'Googlebot', 'https://e.com/x', False),
    ('uppercase-directives', 'USER-AGENT: GOOGLEBOT\nDISALLOW: /x\n',
     'Googlebot', 'https://e.com/x', False),
    ('bom-skipped', '﻿User-agent: *\nDisallow: /\n',
     'Googlebot', 'https://e.com/a', False),
    ('cr-line-endings', 'User-agent: *\rDisallow: /x\r',
     'Googlebot', 'https://e.com/x', False),
    ('disallow-typo', 'User-agent: *\nDissallow: /x\n',
     'Googlebot', 'https://e.com/x', False),
    ('missing-colon', 'User-agent *\nDisallow /x\n',
     'Googlebot', 'https://e.com/x', False),
    ('bare-origin-is-root', 'User-agent: *\nDisallow: /\n',
     'Googlebot', 'https://e.com', False),
    ('robots-txt-not-exempt', 'User-agent: *\nDisallow: /\n',
     'Googlebot', 'https://e.com/robots.txt', False),
    ('wildcards-count-toward-length', 'User-agent: *\nAllow: /docs\nDisallow: /*.pdf$\n',
     'Googlebot', 'https://e.com/docs/a.pdf', False),
    ('non-ascii-pattern-escaped', 'User-agent: *\nDisallow: /café\n',
     'Googlebot', 'https://e.com/caf%C3%A9', False),
    ('escape-case-normalized', 'User-agent: *\nDisallow: /a%3cb\n',
     'Googlebot', 'https://e.com/a%3Cb', False),
    ('dollar-mid-pattern-is-literal', 'User-agent: *\nDisallow: /a$b\n',
     'Googlebot', 'https://e.com/a$b', False),
    ('query-wildcard', 'User-agent: *\nDisallow: /*?\n',
     'Googlebot', 'https://e.com/p?x=1', False),
    ('index-html-allow-covers-directory',
     'User-agent: *\nDisallow: /\nAllow: /index.html\n',
     'Googlebot', 'https://e.com/', True),
    ('specific-group-ignores-star',
     'User-agent: *\nDisallow: /a\n\nUser-agent: Googlebot\nAllow: /b\n',
     'Googlebot', 'https://e.com/a', True),
    ('rule-before-any-agent-ignored', 'Disallow: /\nUser-agent: *\nAllow: /x\n',
     'Googlebot', 'https://e.com/a', True),
]


@pytest.mark.parametrize(
    'robots,user_agent,url,allowed',
    [pytest.param(*case[1:], id=case[0]) for case in GOOGLE_CASES],
)
def test_matches_google(robots, user_agent, url, allowed):
    assert CI.is_allowed(CI.parse_robots(robots), user_agent, url) is allowed


def _google_binary():
    import shutil
    return shutil.which(os.environ.get('ROBOTS_BIN', 'robots'))


@pytest.mark.skipif(_google_binary() is None, reason="Google's robots binary is not on PATH")
@pytest.mark.parametrize(
    'robots,user_agent,url,allowed',
    [pytest.param(*case[1:], id=case[0]) for case in GOOGLE_CASES],
)
def test_google_binary_agrees(tmp_path, robots, user_agent, url, allowed):
    import subprocess
    path = tmp_path / 'robots.txt'
    path.write_bytes(robots.encode('utf-8'))
    result = subprocess.run([_google_binary(), str(path), user_agent, url], capture_output=True, check=False)
    assert result.returncode == (0 if allowed else 1), result.stdout


def test_group_selection_returns_merged_specific_rules():
    parsed = CI.parse_robots('User-agent: Googlebot\nDisallow: /a\n\nUser-agent: googlebot\nDisallow: /b\n')
    group = CI.select_group_for_user_agent(parsed, 'Googlebot/2.1')
    assert group.user_agents == ['googlebot']
    assert [r.path for r in group.rules] == ['/a', '/b']


@pytest.mark.parametrize('url, path', [
    ('https://e.com', '/'),
    ('https://e.com/a/b?x=1#frag', '/a/b?x=1'),
    ('https://e.com?x=1', '/?x=1'),
    ('https://e.com/a;p=1', '/a;p=1'),
    ('/relative/path', '/relative/path'),
])
def test_path_params_query(url, path):
    assert CI.path_params_query(url) == path


# ----- More sanity checks ----------------------------------------------------


def findings_for(text, allow_catch_all=False, raw_bytes=None):
    parsed = CI.parse_robots(text)
    return sorted(
        (f.severity, f.check)
        for f in CI.run_sanity_checks(parsed, text, allow_catch_all, raw_bytes=raw_bytes)
    )


def test_bom_does_not_hide_a_catch_all_disallow():
    text = '﻿User-agent: *\nDisallow: /\n'
    assert ('error', 'catch_all_disallow') in findings_for(text)
    assert ('warning', 'bom') in findings_for(text)


@pytest.mark.parametrize('text', [
    'User-agent: *\nDisallow: /*\n',
    'User-agent: Googlebot\nDisallow: /\n',
    'User-agent: Bingbot\nDisallow: /x\nUser-agent: *\nDisallow: /\n',
])
def test_catch_all_variants(text):
    assert ('error', 'catch_all_disallow') in findings_for(text)


def test_catch_all_for_another_crawler_is_fine():
    assert ('error', 'catch_all_disallow') not in findings_for('User-agent: GPTBot\nDisallow: /\n')


@pytest.mark.parametrize('text, warned', [
    ('User-agent: *\nDisallow: /static/*\n', True),
    ('User-agent: *\nDisallow: /_next/static/\n', True),
    ('User-agent: *\nDisallow: /*.js$\n', True),
    ('User-agent: *\nDisallow: /static/\nAllow: /static/*.css$\nAllow: /static/*.js$\n', False),
    ('User-agent: *\nDisallow: /admin/\n', False),
    ('User-agent: Googlebot\nAllow: /\n\nUser-agent: *\nDisallow: /assets/\n', False),
])
def test_asset_blocking_is_judged_for_googlebot(text, warned):
    assert (('warning', 'asset_blocked') in findings_for(text)) is warned


def test_lint_warnings():
    text = ('Disallow: /early\nUser-agent: *\nDissallow: /x\nDisallow /y\n'
            'Noindex: /z\n')
    assert findings_for(text) == [
        ('warning', 'directive_typo'),
        ('warning', 'missing_colon'),
        ('warning', 'rule_before_user_agent'),
        ('warning', 'unsupported_directive'),
    ]


def test_file_over_500_kib_is_an_error():
    text = 'User-agent: *\nDisallow: /x\n' + '#' * (500 * 1024)
    assert ('error', 'file_too_large') in findings_for(text, raw_bytes=text.encode())


def test_crawl_delay_only_warns_for_googlebot_groups():
    assert findings_for('User-agent: *\nCrawl-delay: 5\n') == []


@pytest.mark.parametrize('sitemap', ['/sitemap.xml', 'https:/sitemap.xml', 'ftp://e.com/s.xml'])
def test_sitemap_must_be_an_absolute_http_url(sitemap):
    assert ('error', 'sitemap_not_absolute') in findings_for(f'Sitemap: {sitemap}\n')


# ----- Command line -------------------------------------------------------------


@pytest.fixture
def cli(monkeypatch, capsys):
    from conftest import run_main

    def go(*argv):
        return run_main(CI, monkeypatch, capsys, *argv)
    return go


def test_cli_passes_the_shipping_suite(tmp_path, cli):
    robots = tmp_path / 'robots.txt'
    robots.write_text(SHIPPING_ROBOTS)
    code, report, _ = cli('--robots', str(robots), '--tests', str(CHAPTER_DIR / 'tests' / 'robots-tests.yaml'))
    assert (code, report) == (0, {'findings': []})


def test_cli_strict_promotes_warnings(tmp_path, cli):
    robots = tmp_path / 'robots.txt'
    robots.write_text('User-agent: *\nDisallow: /static/\n')
    assert cli('--robots', str(robots))[0] == 0
    code, report, _ = cli('--robots', str(robots), '--strict')
    assert code == 1 and report['findings'][0]['severity'] == 'error'


def test_cli_reads_invalid_utf8_with_a_warning(tmp_path, cli):
    robots = tmp_path / 'robots.txt'
    robots.write_bytes(b'User-agent: *\nDisallow: /caf\xe9\n')
    code, report, _ = cli('--robots', str(robots))
    assert code == 0 and [f['check'] for f in report['findings']] == ['encoding']


@pytest.mark.parametrize('suite', [
    None,
    '',
    'allowed: nope\n',
    'allowed:\n  - url: https://e.com/\n',
    'blocked:\n  - user_agent: Googlebot\n',
    'alowed:\n  - user_agent: Googlebot\n    url: https://e.com/\n',
    'allowed: [\n',
])
def test_cli_bad_inputs_exit_two(tmp_path, cli, suite):
    robots = tmp_path / 'robots.txt'
    robots.write_text('User-agent: *\nDisallow:\n')
    if suite is None:
        code, report, err = cli('--robots', str(tmp_path / 'missing.txt'))
    else:
        tests = tmp_path / 'suite.yaml'
        tests.write_text(suite)
        code, report, err = cli('--robots', str(robots), '--tests', str(tests))
    assert code == 2 and report is None and err.startswith('error:')


def test_cli_robots_url(site, cli):
    url = site.add('/robots.txt', '﻿User-agent: *\nDisallow: /\n'.encode())
    code, report, _ = cli('--robots-url', url)
    assert code == 1
    assert {f['check'] for f in report['findings']} >= {'bom', 'catch_all_disallow'}


@pytest.mark.parametrize('status', [404, 500])
def test_cli_robots_url_error_status_exits_two(site, cli, status):
    url = site.add('/robots.txt', 'x', status=status)
    code, _, err = cli('--robots-url', url)
    assert code == 2 and str(status) in err
