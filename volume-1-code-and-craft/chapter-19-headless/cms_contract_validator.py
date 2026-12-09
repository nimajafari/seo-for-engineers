#!/usr/bin/env python3
"""
cms_contract_validator.py

Asserts that a CMS API response contains all required SEO fields,
that they have the expected types, and that locale coverage is
complete. From Chapter 19 section 19.5, the validation practice
the chapter argues "catches CMS schema drift at the integration
boundary rather than after it reaches production."

Works against REST and GraphQL endpoints. The contract is a
Python dict (or JSON file) mapping field paths to type and
nullability constraints; the validator walks the contract and
reports violations. --require-locales checks locale coverage
against the record's alternateLocales list.

Exit status: 0 when every record passes, 1 when any record has
violations, 2 on a usage error, a bad contract, or a fetch error.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import requests

_ISO_DATETIME_RE = re.compile(
    r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$'
)


# ----------------------------------------------------------------
# Default contract: the chapter's recommended minimum SEO field set
# ----------------------------------------------------------------

DEFAULT_CONTRACT = {
    'slug': {'type': 'string', 'nullable': False, 'non_empty': True},
    'title': {'type': 'string', 'nullable': False, 'non_empty': True},
    'publishedAt': {'type': 'string', 'nullable': False, 'iso_datetime': True},
    'updatedAt': {'type': 'string', 'nullable': False, 'iso_datetime': True},
    'status': {
        'type': 'string',
        'nullable': False,
        'enum': ['published', 'draft', 'archived'],
    },
    'seo.metaTitle': {'type': 'string', 'nullable': True},
    'seo.metaDescription': {'type': 'string', 'nullable': True},
    'seo.canonicalOverride': {
        'type': 'string',
        'nullable': True,
        'valid_url_or_null': True,
    },
    'seo.noindex': {'type': 'boolean', 'nullable': False},
    'seo.ogImage.url': {
        'type': 'string',
        'nullable': True,
        'valid_url_or_null': True,
    },
}


KNOWN_RULES = {
    'type', 'nullable', 'non_empty', 'enum', 'iso_datetime',
    'valid_url_or_null',
}


class ContractError(ValueError):
    """The contract itself is malformed."""


def check_contract(contract: object) -> dict:
    """Reject contracts with unknown rule names or types: a typo such
    as "nulable" would otherwise silently disable the check."""
    if not isinstance(contract, dict) or not contract:
        raise ContractError('contract must be a non-empty JSON object')
    problems = []
    for path, rules in contract.items():
        if not isinstance(rules, dict):
            problems.append(f'{path}: rules must be an object')
            continue
        unknown = sorted(set(rules) - KNOWN_RULES)
        if unknown:
            problems.append(f'{path}: unknown rule(s) {", ".join(unknown)}')
        if 'type' in rules and rules['type'] not in _PYTHON_TYPES:
            problems.append(f'{path}: unknown type {rules["type"]!r}')
        if 'enum' in rules and not isinstance(rules['enum'], list):
            problems.append(f'{path}: enum must be a list')
    if problems:
        raise ContractError('invalid contract:\n  ' + '\n  '.join(problems))
    return contract


# ----------------------------------------------------------------
# Validation
# ----------------------------------------------------------------

@dataclass
class Violation:
    path: str
    rule: str
    expected: str
    observed: str


@dataclass
class ValidationResult:
    record_id: str
    violations: list[Violation] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return len(self.violations) == 0


def _walk_path(record: dict, path: str) -> tuple[bool, Any]:
    """Walk a dotted path through a nested dict. Returns (found, value)."""
    parts = path.split('.')
    cursor: Any = record
    for part in parts:
        if cursor is None:
            return True, None
        if not isinstance(cursor, dict):
            return False, None
        if part not in cursor:
            return False, None
        cursor = cursor[part]
    return True, cursor


_PYTHON_TYPES = {
    'string': str,
    'boolean': bool,
    'integer': int,
    'number': (int, float),
    'array': list,
    'object': dict,
}


def _is_iso_datetime(s: str) -> bool:
    """ISO 8601 date-time shape and a real calendar date and time."""
    if not _ISO_DATETIME_RE.match(s):
        return False
    try:
        datetime.fromisoformat(s)
    except ValueError:
        return False
    return True


def _matches_type(value: Any, expected_type: str) -> bool:
    # bool is a subclass of int in Python, but true is not a number
    # in JSON.
    if isinstance(value, bool) and expected_type in ('integer', 'number'):
        return False
    return isinstance(value, _PYTHON_TYPES[expected_type])


def _is_valid_absolute_url(s: str) -> bool:
    try:
        parsed = urlparse(s)
        return parsed.scheme in ('http', 'https') and bool(parsed.netloc)
    except ValueError:
        return False


def validate_record(
    record: dict,
    contract: dict,
    record_id: str = '<unnamed>',
) -> ValidationResult:
    result = ValidationResult(record_id=record_id)

    if not isinstance(record, dict):
        result.violations.append(Violation(
            path='(record)',
            rule='presence',
            expected='a JSON object',
            observed=('null (record not found)' if record is None
                      else type(record).__name__),
        ))
        return result

    for path, rules in contract.items():
        found, value = _walk_path(record, path)

        # Field missing entirely (different from null).
        if not found:
            result.violations.append(Violation(
                path=path,
                rule='presence',
                expected='field present in response',
                observed='field missing',
            ))
            continue

        # Null check.
        if value is None:
            if not rules.get('nullable', True):
                result.violations.append(Violation(
                    path=path,
                    rule='nullable',
                    expected='non-null value',
                    observed='null',
                ))
            continue  # No further checks on null values.

        # Type check.
        expected_type = rules.get('type')
        if (expected_type and expected_type in _PYTHON_TYPES
                and not _matches_type(value, expected_type)):
            result.violations.append(Violation(
                path=path,
                rule='type',
                expected=expected_type,
                observed=type(value).__name__,
            ))
            continue

        # Non-empty string.
        if (rules.get('non_empty') and isinstance(value, str)
                and not value.strip()):
            result.violations.append(Violation(
                path=path,
                rule='non_empty',
                expected='non-empty string',
                observed='empty string',
            ))

        # Enum check.
        if 'enum' in rules and value not in rules['enum']:
            result.violations.append(Violation(
                path=path,
                rule='enum',
                expected=f'one of {rules["enum"]}',
                observed=repr(value),
            ))

        # ISO datetime check.
        if (rules.get('iso_datetime') and isinstance(value, str)
                and not _is_iso_datetime(value)):
            result.violations.append(Violation(
                path=path,
                rule='iso_datetime',
                expected='ISO 8601 datetime',
                observed=value[:40],
            ))

        # Valid URL (or null, since nullable was already checked).
        if (rules.get('valid_url_or_null') and isinstance(value, str)
                and not _is_valid_absolute_url(value)):
            result.violations.append(Violation(
                path=path,
                rule='valid_url',
                expected='absolute URL or null',
                observed=value[:60],
            ))

    return result


def check_locales(
    record: Any,
    required: list[str],
    own_locale: str | None = None,
    path: str = 'alternateLocales',
) -> list[Violation]:
    """Locale coverage: every required locale is the record's own
    (own_locale, e.g. the query's $locale) or appears as a "locale"
    in the list at path."""
    found, entries = _walk_path(record, path) if isinstance(record, dict) \
        else (False, None)
    if not found or not isinstance(entries, list):
        return [Violation(path=path, rule='locales',
                          expected='a list of {locale, ...} objects',
                          observed='field missing' if not found
                          else type(entries).__name__)]
    present = {e.get('locale') for e in entries if isinstance(e, dict)}
    if own_locale:
        present.add(own_locale)
    missing = [loc for loc in required if loc not in present]
    if not missing:
        return []
    return [Violation(path=path, rule='locales',
                      expected=f'covers {", ".join(required)}',
                      observed=f'missing {", ".join(missing)}')]


# ----------------------------------------------------------------
# Fetching
# ----------------------------------------------------------------

def _walk_record_path(body: Any, record_path: str | None) -> Any:
    cursor: Any = body
    for part in (record_path.split('.') if record_path else []):
        if not isinstance(cursor, dict) or part not in cursor:
            raise RuntimeError(
                f'response does not contain record_path "{record_path}"'
            )
        cursor = cursor[part]
    return cursor


def fetch_rest(url: str, record_path: str | None = None) -> Any:
    response = requests.get(url, timeout=15)
    response.raise_for_status()
    return _walk_record_path(response.json(), record_path)


def fetch_graphql(
    endpoint: str,
    query: str,
    variables: dict,
    record_path: str = 'data',
) -> dict:
    response = requests.post(
        endpoint,
        json={'query': query, 'variables': variables},
        timeout=15,
    )
    response.raise_for_status()
    body = response.json()
    if not isinstance(body, dict):
        raise RuntimeError('GraphQL response is not a JSON object')
    if body.get('errors'):
        raise RuntimeError(f'GraphQL errors: {body["errors"]}')
    return _walk_record_path(body, record_path)


# ----------------------------------------------------------------
# Output
# ----------------------------------------------------------------

def format_text(result: ValidationResult) -> str:
    lines = [f'\nrecord: {result.record_id}', '=' * 60]
    if result.passed:
        lines.append('  ✓ all contract checks passed')
    else:
        lines.extend(
            f'  ✗ {v.path}'
            f'\n    rule:     {v.rule}'
            f'\n    expected: {v.expected}'
            f'\n    observed: {v.observed}'
            for v in result.violations
        )
        lines.append(f'\n  {len(result.violations)} violation(s)')
    return '\n'.join(lines)


# ----------------------------------------------------------------
# CLI
# ----------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    src = parser.add_mutually_exclusive_group(required=True)
    src.add_argument('--url',
                     help='REST endpoint returning the record as JSON')
    src.add_argument('--graphql',
                     help='GraphQL endpoint URL')

    parser.add_argument('--query',
                        help='GraphQL query (or @file.gql to read from file)')
    parser.add_argument('--variables', default='{}',
                        help='GraphQL variables JSON (default: {})')
    parser.add_argument('--record-path',
                        help='Dotted path to the record in the response '
                             '(default: data.page for GraphQL, the whole '
                             'body for REST)')

    parser.add_argument('--contract',
                        help='Path to JSON contract file (default: built-in)')
    parser.add_argument('--batch',
                        help='File of record IDs, one per line: substituted '
                             'into --url via {id}, or sent as the GraphQL '
                             'variable named by --batch-var')
    parser.add_argument('--batch-var', default='slug',
                        help='GraphQL variable that receives each --batch ID '
                             '(default: slug, as in test/page-by-slug.gql)')
    parser.add_argument('--require-locales',
                        help='Comma-separated locales the record must cover '
                             '(its own $locale plus alternateLocales)')

    args = parser.parse_args(argv)

    def fail(message: str) -> int:
        parser.print_usage(sys.stderr)
        sys.stderr.write(f'error: {message}\n')
        return 2

    # Load contract.
    try:
        if args.contract:
            with open(args.contract, encoding='utf-8') as f:
                contract = json.load(f)
        else:
            contract = DEFAULT_CONTRACT
        check_contract(contract)
    except (OSError, ValueError) as exc:
        return fail(f'cannot use contract {args.contract}: {exc}')

    try:
        base_variables = json.loads(args.variables)
    except ValueError as exc:
        return fail(f'--variables is not valid JSON: {exc}')
    if not isinstance(base_variables, dict):
        return fail('--variables must be a JSON object')

    required_locales = [loc.strip() for loc in
                        (args.require_locales or '').split(',') if loc.strip()]

    # Load GraphQL query if needed.
    query = None
    if args.graphql:
        if not args.query:
            return fail('--graphql requires --query')
        if args.query.startswith('@'):
            try:
                query = Path(args.query[1:]).read_text(encoding='utf-8')
            except OSError as exc:
                return fail(f'cannot read query file: {exc}')
        else:
            query = args.query
    record_path = args.record_path or ('data.page' if args.graphql else None)

    # Build list of record fetches: (label, variables, fetcher).
    fetches: list[tuple[str, dict, Callable[[], Any]]] = []

    def graphql_fetch(variables: dict) -> Callable[[], Any]:
        return lambda: fetch_graphql(args.graphql, query, variables, record_path)

    if args.batch:
        try:
            with open(args.batch, encoding='utf-8') as f:
                ids = [line.strip() for line in f
                       if line.strip() and not line.lstrip().startswith('#')]
        except OSError as exc:
            return fail(f'cannot read --batch file: {exc}')
        if not ids:
            return fail(f'--batch file {args.batch} lists no IDs')
        for record_id in ids:
            if args.url:
                url = args.url.replace('{id}', quote(record_id, safe=''))
                fetches.append((record_id, base_variables,
                                lambda u=url: fetch_rest(u, record_path)))
            else:
                variables = {**base_variables, args.batch_var: record_id}
                fetches.append((record_id, variables, graphql_fetch(variables)))
    elif args.url:
        fetches.append((args.url, base_variables,
                        lambda: fetch_rest(args.url, record_path)))
    else:
        fetches.append((args.graphql, base_variables,
                        graphql_fetch(base_variables)))

    # Execute.
    failed = errored = False
    for record_id, variables, fetcher in fetches:
        try:
            record = fetcher()
        except (requests.RequestException, RuntimeError, ValueError) as e:
            sys.stderr.write(f'\nerror fetching {record_id}: {e}\n')
            errored = True
            continue

        result = validate_record(record, contract, record_id=record_id)
        if required_locales and isinstance(record, dict):
            result.violations.extend(check_locales(
                record, required_locales, variables.get('locale')))
        print(format_text(result))
        failed = failed or not result.passed

    if errored:
        return 2
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
