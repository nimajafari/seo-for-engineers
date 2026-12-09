"""cms_contract_validator.py: the rules, and the CLI against a local
REST and GraphQL endpoint."""

from __future__ import annotations

import json

import pytest
from conftest import CHAPTER, run_script

import cms_contract_validator as ccv

QUERY = CHAPTER / 'test' / 'page-by-slug.gql'


def record(**overrides) -> dict:
    base = {
        'slug': 'hello-world',
        'title': 'Hello',
        'status': 'published',
        'publishedAt': '2026-11-01T09:00:00Z',
        'updatedAt': '2026-11-02T10:30:00.123+05:30',
        'seo': {
            'metaTitle': None,
            'metaDescription': 'Desc',
            'canonicalOverride': None,
            'noindex': False,
            'ogImage': {'url': 'https://cdn.example.com/og.jpg'},
        },
        'alternateLocales': [{'locale': 'de', 'slug': 'hallo-welt'}],
    }
    base.update(overrides)
    return base


def rules_hit(result) -> set[tuple[str, str]]:
    return {(v.path, v.rule) for v in result.violations}


# --- Rules ---------------------------------------------------------------

def test_valid_record_passes():
    assert ccv.validate_record(record(), ccv.DEFAULT_CONTRACT).passed


@pytest.mark.parametrize('value', [
    '2026-13-45T25:61:61Z',   # right shape, impossible date and time
    '2026-02-30T10:00:00Z',
    '2026-11-01',             # a date, not a date-time
    'yesterday',
])
def test_iso_datetime_rejects_impossible_values(value):
    result = ccv.validate_record(record(publishedAt=value), ccv.DEFAULT_CONTRACT)
    assert ('publishedAt', 'iso_datetime') in rules_hit(result)


@pytest.mark.parametrize('expected_type', ['integer', 'number'])
def test_booleans_are_not_numbers(expected_type):
    contract = {'wordCount': {'type': expected_type}}
    assert not ccv.validate_record({'wordCount': True}, contract).passed
    assert ccv.validate_record({'wordCount': 12}, contract).passed


def test_null_seo_block_reports_non_nullable_children():
    result = ccv.validate_record(record(seo=None), ccv.DEFAULT_CONTRACT)
    assert rules_hit(result) == {('seo.noindex', 'nullable')}


def test_missing_field_and_bad_values():
    bad = record(status='live', title='  ')
    del bad['slug']
    bad['seo'] = {**bad['seo'], 'canonicalOverride': '/relative'}
    assert rules_hit(ccv.validate_record(bad, ccv.DEFAULT_CONTRACT)) == {
        ('slug', 'presence'), ('status', 'enum'), ('title', 'non_empty'),
        ('seo.canonicalOverride', 'valid_url'),
    }


@pytest.mark.parametrize('value, observed', [
    (None, 'null (record not found)'),
    ([], 'list'),
])
def test_non_object_record_is_one_clear_violation(value, observed):
    result = ccv.validate_record(value, ccv.DEFAULT_CONTRACT)
    assert [(v.path, v.observed) for v in result.violations] == [('(record)', observed)]


@pytest.mark.parametrize('contract, message', [
    ({'title': {'type': 'string', 'nulable': False}}, 'nulable'),
    ({'title': {'type': 'str'}}, "'str'"),
    ({'title': 'string'}, 'rules must be an object'),
    ({}, 'non-empty'),
])
def test_contract_typos_are_rejected(contract, message):
    with pytest.raises(ccv.ContractError, match=message):
        ccv.check_contract(contract)


def test_default_contract_is_valid():
    ccv.check_contract(ccv.DEFAULT_CONTRACT)


def test_locale_coverage():
    rec = record()
    assert ccv.check_locales(rec, ['en', 'de'], own_locale='en') == []
    missing = ccv.check_locales(rec, ['en', 'de', 'fr'], own_locale='en')
    assert [v.observed for v in missing] == ['missing fr']
    no_list = ccv.check_locales(record(alternateLocales=None), ['de'])
    assert no_list[0].rule == 'locales'


# --- CLI -----------------------------------------------------------------

@pytest.fixture
def cms(site):
    """A GraphQL endpoint that enforces the shipped query's required
    variables, as a real server would."""
    def graphql(payload: dict) -> dict:
        assert 'query PageBySlug' in payload['query']
        variables = payload.get('variables') or {}
        missing = [n for n in ('slug', 'locale') if n not in variables]
        if missing:
            return {'errors': [
                {'message': f'Variable "${n}" of required type "String!" '
                            'was not provided.'} for n in missing]}
        if variables['slug'] == 'missing':
            return {'data': {'page': None}}
        return {'data': {'page': record(slug=variables['slug'])}}
    site.graphql = graphql
    return site


def test_cli_graphql_single(cms):
    result = run_script('cms_contract_validator.py', '--graphql', cms.base + '/graphql',
                        '--query', f'@{QUERY}',
                        '--variables', '{"slug":"smoke-test","locale":"en"}')
    assert result.returncode == 0, result.stdout + result.stderr
    assert 'all contract checks passed' in result.stdout


def test_cli_graphql_batch_sends_slug(cms, tmp_path):
    ids = tmp_path / 'slugs.txt'
    ids.write_text('# canonical records\nhello-world\nabout\n')
    result = run_script('cms_contract_validator.py', '--graphql', cms.base + '/graphql',
                        '--query', f'@{QUERY}', '--variables', '{"locale":"en"}',
                        '--batch', ids)
    assert result.returncode == 0, result.stdout + result.stderr
    sent = [r[2]['variables'] for r in cms.requests]
    assert sent == [{'locale': 'en', 'slug': 'hello-world'},
                    {'locale': 'en', 'slug': 'about'}]


def test_cli_graphql_not_found_and_locales(cms):
    args = ['--graphql', cms.base + '/graphql', '--query', f'@{QUERY}']
    missing = run_script('cms_contract_validator.py', *args,
                         '--variables', '{"slug":"missing","locale":"en"}')
    assert missing.returncode == 1
    assert 'record not found' in missing.stdout
    locales = run_script('cms_contract_validator.py', *args,
                         '--variables', '{"slug":"x","locale":"en"}',
                         '--require-locales', 'en,de,fr')
    assert locales.returncode == 1
    assert 'missing fr' in locales.stdout


def test_cli_rest_batch_encodes_ids_and_record_path(site, tmp_path):
    site.add('/posts/hello%20world', {'data': record()})
    ids = tmp_path / 'ids.txt'
    ids.write_text('hello world\n')
    result = run_script('cms_contract_validator.py', '--url', site.base + '/posts/{id}',
                        '--batch', ids, '--record-path', 'data')
    assert result.returncode == 0, result.stdout + result.stderr


def test_cli_rest_violation_exits_1(site):
    url = site.add('/posts/a', record(status='live'))
    result = run_script('cms_contract_validator.py', '--url', url)
    assert result.returncode == 1
    assert 'rule:     enum' in result.stdout


def test_cli_custom_contract(site, tmp_path):
    url = site.add('/posts/a', {**record(), 'wordCount': True})
    contract = tmp_path / 'contract.json'
    contract.write_text(json.dumps({'wordCount': {'type': 'integer', 'nullable': False}}))
    result = run_script('cms_contract_validator.py', '--url', url, '--contract', contract)
    assert result.returncode == 1
    assert 'expected: integer' in result.stdout


@pytest.mark.parametrize('args', [
    ['--graphql', 'http://127.0.0.1:9/graphql', '--query', '@nope.gql'],
    ['--graphql', 'http://127.0.0.1:9/graphql'],
    ['--url', 'http://127.0.0.1:9/x', '--variables', '{bad'],
    ['--url', 'http://127.0.0.1:9/x', '--contract', 'nope.json'],
])
def test_cli_usage_errors_exit_2_without_traceback(args):
    result = run_script('cms_contract_validator.py', *args)
    assert result.returncode == 2
    assert 'Traceback' not in result.stderr


def test_cli_typo_in_contract_exits_2(tmp_path):
    contract = tmp_path / 'c.json'
    contract.write_text('{"title": {"type": "string", "non_emtpy": true}}')
    result = run_script('cms_contract_validator.py', '--url', 'http://127.0.0.1:9/x',
                        '--contract', contract)
    assert result.returncode == 2
    assert 'non_emtpy' in result.stderr


def test_cli_fetch_error_exits_2():
    result = run_script('cms_contract_validator.py', '--url', 'http://127.0.0.1:9/x')
    assert result.returncode == 2
    assert 'error fetching' in result.stderr
