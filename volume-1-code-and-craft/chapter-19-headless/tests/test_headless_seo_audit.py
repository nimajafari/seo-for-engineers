"""headless_seo_audit.py against a local origin."""

from __future__ import annotations

import json

import pytest
from conftest import run_script

import headless_seo_audit as audit

TEXT = '<main><h1>Widget</h1><p>' + 'Real server-rendered copy. ' * 10 + '</p></main>'


def page(body: str = TEXT, extra_head: str = '', title: str = 'Widget') -> str:
    return (
        '<!doctype html><html><head><meta charset="utf-8">'
        f'<title>{title}</title>'
        '<meta name="description" content="A widget.">'
        '<link rel="canonical" href="https://www.example.com/products/widget">'
        '<meta property="og:title" content="Widget">'
        '<meta property="og:description" content="A widget.">'
        '<meta property="og:image" content="https://cdn.example.com/w.jpg">'
        '<script type="application/ld+json">{"@type": "Product"}</script>'
        f'{extra_head}</head><body>{body}</body></html>'
    )


def by_name(result) -> dict:
    return {a.name: a for a in result.assertions}


def test_good_page_passes(site):
    result = audit.audit_url(site.add('/ok', page()))
    assert result.passed, [a for a in result.assertions if not a.passed]
    assert len(result.assertions) == 12


@pytest.mark.parametrize('extra_head', [
    '<meta name="robots" content="noindex, follow">',
    '<meta name="googlebot" content="NOINDEX">',
    '<meta name="robots" content="none">',
])
def test_meta_robots_noindex_fails(site, extra_head):
    result = audit.audit_url(site.add('/p', page(extra_head=extra_head)))
    assert not by_name(result)['meta_robots_not_noindex'].passed


@pytest.mark.parametrize('headers, passes', [
    ([('X-Robots-Tag', 'noindex')], False),
    ([('X-Robots-Tag', 'none')], False),
    ([('X-Robots-Tag', 'googlebot: noindex, nofollow')], False),
    ([('X-Robots-Tag', 'otherbot: noindex')], True),
    # Separate header lines: the scope of the first ends with its line.
    ([('X-Robots-Tag', 'otherbot: noindex'), ('X-Robots-Tag', 'nofollow')], True),
    ([('X-Robots-Tag', 'unavailable_after: 25 Jun 2030 15:00:00 PST')], True),
    ([('X-Robots-Tag', 'max-snippet: 50, max-image-preview: large')], True),
])
def test_x_robots_tag_directives(site, headers, passes):
    result = audit.audit_url(site.add('/p', page(), headers=headers))
    assert by_name(result)['x_robots_tag_not_noindex'].passed is passes


def test_client_side_rendering_shell_fails(site):
    shell = '<div id="__next"></div>' + (
        '<script src="/_next/static/chunks/main-abc123.js"></script>' * 20)
    shell += '<noscript>You need to enable JavaScript to run this app.</noscript>'
    result = audit.audit_url(site.add('/csr', page(body=shell)))
    check = by_name(result)['non_empty_body']
    assert not check.passed
    assert check.observed == '0 chars'


def test_conflicting_canonicals_fail(site):
    extra = '<link rel="canonical" href="https://www.example.com/other">'
    result = audit.audit_url(site.add('/p', page(extra_head=extra)))
    assert not by_name(result)['canonical_tag'].passed


def test_relative_canonical_fails(site):
    html = page().replace('https://www.example.com/products/widget', '/products/widget')
    assert not by_name(audit.audit_url(site.add('/p', html)))['canonical_tag'].passed


def test_invalid_json_ld_fails(site):
    # What product_schema.tsx emitted before it escaped "</script>".
    html = page().replace(
        '<script type="application/ld+json">{"@type": "Product"}</script>',
        '<script type="application/ld+json">{"description":"x </script>'
        '<script>alert(1)</script>"}</script>')
    assert not by_name(audit.audit_url(site.add('/p', html)))['jsonld_parses'].passed


def test_charset_from_meta_when_header_has_none(site):
    url = site.add('/cafe', page(title='Café'), content_type='text/html')
    assert by_name(audit.audit_url(url))['title_tag'].observed == 'Café'


@pytest.mark.parametrize('status', [301, 308])
def test_permanent_redirect_301_or_308(site, status):
    url = site.add('/old', status=status, headers=[('Location', '/new')])
    result = audit.audit_url(url, expect_status=audit.PERMANENT_REDIRECTS,
                             expect_redirect_to='/new')
    assert result.passed, result.assertions


def test_temporary_redirect_fails_expect_301(site):
    url = site.add('/old', status=302, headers=[('Location', '/new')])
    result = audit.audit_url(url, expect_status=audit.PERMANENT_REDIRECTS,
                             expect_redirect_to='/new')
    assert not by_name(result)['status_code'].passed


# --- CLI -----------------------------------------------------------------

def test_cli_expect_410_and_404(site):
    gone = site.add('/gone', 'gone', status=410)
    assert run_script('headless_seo_audit.py', '--expect-410', gone).returncode == 0
    assert run_script('headless_seo_audit.py', '--expect-404', gone).returncode == 1


def test_cli_expect_301_accepts_308(site):
    url = site.add('/old', status=308, headers=[('Location', '/new')])
    result = run_script('headless_seo_audit.py', '--expect-301', '/new', url)
    assert result.returncode == 0, result.stdout


def test_cli_batch_json_is_one_document(site):
    site.add('/ok', page())
    site.add('/bad', page(extra_head='<meta name="robots" content="noindex">'))
    result = run_script('headless_seo_audit.py', '--batch', '--json',
                        '--base-url', site.base, stdin='/ok\n# comment\n/bad\n')
    assert result.returncode == 1
    doc = json.loads(result.stdout)
    assert [(d['url'], d['passed']) for d in doc] == [
        (site.base + '/ok', True), (site.base + '/bad', False)]


def test_cli_single_json_is_an_object(site):
    result = run_script('headless_seo_audit.py', '--json', site.add('/ok', page()))
    assert result.returncode == 0
    assert json.loads(result.stdout)['passed'] is True


def test_cli_base_url_keeps_its_path(site):
    site.add('/app/ok', page())
    result = run_script('headless_seo_audit.py', '--batch', '--base-url',
                        site.base + '/app', stdin='/ok\n')
    assert result.returncode == 0, result.stdout


def test_cli_empty_batch_is_a_usage_error():
    result = run_script('headless_seo_audit.py', '--batch', stdin='\n# none\n')
    assert result.returncode == 2


def test_cli_fetch_error_exits_2():
    result = run_script('headless_seo_audit.py', '--timeout', '2',
                        'http://127.0.0.1:9/unreachable')
    assert result.returncode == 2
    assert 'error fetching' in result.stderr


def test_cli_googlebot_user_agent(site):
    url = site.add('/ok', page())
    assert run_script('headless_seo_audit.py', '--googlebot', url).returncode == 0
    assert site.user_agents[-1] == audit.GOOGLEBOT_USER_AGENT
