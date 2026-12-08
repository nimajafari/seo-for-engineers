"""enrich_logs.py end to end: normalized JSON Lines in, Parquet out,
with ranges served from a pre-seeded cache (no network)."""

from __future__ import annotations

import gzip
import json
import os

import duckdb
import pytest
from conftest import CLAUDEBOT_IP, GOOGLEBOT_IP, GOOGLEBOT_IPV6, UNKNOWN_IP, run_script

import enrich_logs


def _row(ts: str, ip: str, uri: str = '/', request_time=0.05, **extra) -> dict:
    row = {
        'timestamp': ts, 'remote_addr': ip, 'method': 'GET',
        'host': 'www.example.com', 'uri': uri, 'path': uri.split('?')[0],
        'status': 200, 'bytes_sent': 10, 'referer': '',
        'user_agent': 'Googlebot/2.1', 'request_time': request_time,
    }
    row.update(extra)
    return row


def _write(path, rows) -> None:
    data = ''.join(json.dumps(r) + '\n' for r in rows).encode()
    path.write_bytes(gzip.compress(data) if path.suffix == '.gz' else data)


def _enrich(tmp_path, cache_dir, rows, *args, tz='Asia/Tokyo'):
    src = tmp_path / 'normalized.ndjson'
    _write(src, rows)
    out = tmp_path / 'enriched.parquet'
    # A non-UTC machine time zone must not shift the stored timestamps.
    env = {**os.environ, 'TZ': tz}
    result = run_script('enrich_logs.py', '--input', src, '--output', out,
                        '--cache-dir', cache_dir, *args, env=env)
    return result, out


def _query(out, sql):
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    return con.execute(sql.format(t=f"read_parquet('{out}')")).fetchall()


def test_timestamps_are_stored_as_utc(tmp_path, cache_dir):
    result, out = _enrich(tmp_path, cache_dir, [
        _row('2026-12-07T23:30:00+00:00', GOOGLEBOT_IP),
        _row('2026-12-07T10:00:00-05:00', UNKNOWN_IP),
    ])
    assert result.returncode == 0, result.stderr
    stamps = _query(out, 'SELECT strftime(timestamp, \'%Y-%m-%d %H:%M\') FROM {t}')
    assert [s for (s,) in stamps] == ['2026-12-07 23:30', '2026-12-07 15:00']


def test_verification_purpose_and_anonymization(tmp_path, cache_dir):
    result, out = _enrich(tmp_path, cache_dir, [
        _row('2026-12-07T10:00:00+00:00', GOOGLEBOT_IP),
        _row('2026-12-07T10:00:01+00:00', f'::ffff:{GOOGLEBOT_IP}'),
        _row('2026-12-07T10:00:02+00:00', GOOGLEBOT_IPV6),
        _row('2026-12-07T10:00:03+00:00', CLAUDEBOT_IP),
        _row('2026-12-07T10:00:04+00:00', UNKNOWN_IP),
    ])
    assert result.returncode == 0, result.stderr
    rows = _query(out, 'SELECT remote_addr, verified_crawler, crawler_purpose, '
                       'verified_googlebot FROM {t} ORDER BY timestamp')
    assert rows == [
        ('66.249.66.0', 'googlebot', 'search', True),
        ('66.249.66.0', 'googlebot', 'search', True),
        ('2001:4860:4801::', 'googlebot', 'search', True),
        ('216.73.216.0', 'claudebot', 'ai_training', False),
        ('203.0.113.0', '', '', False),
    ]


def test_no_anonymize_keeps_full_address(tmp_path, cache_dir):
    result, out = _enrich(tmp_path, cache_dir,
                          [_row('2026-12-07T10:00:00Z', GOOGLEBOT_IP)],
                          '--no-anonymize')
    assert result.returncode == 0, result.stderr
    assert _query(out, 'SELECT remote_addr FROM {t}') == [(GOOGLEBOT_IP,)]


def test_schema_is_stable_when_request_time_is_all_null(tmp_path, cache_dir):
    # Cloudflare jobs without EdgeEndTimestamp have no timings at all.
    result, out = _enrich(tmp_path, cache_dir, [
        _row('2026-12-07T10:00:00Z', GOOGLEBOT_IP, request_time=None),
    ])
    assert result.returncode == 0, result.stderr
    types = dict(_query(out, 'SELECT column_name, column_type FROM '
                             '(DESCRIBE SELECT * FROM {t})'))
    assert types['request_time'] == 'DOUBLE'
    assert types['timestamp'] == 'TIMESTAMP'
    assert types['status'] == 'INTEGER'


def test_glob_of_gzipped_inputs_and_query_string_path(tmp_path, cache_dir):
    for day in ('01', '02'):
        _write(tmp_path / f'access-{day}.ndjson.gz',
               [_row(f'2026-12-{day}T10:00:00Z', GOOGLEBOT_IP, '/a/b?x=1')])
    out = tmp_path / 'out.parquet'
    result = run_script('enrich_logs.py', '--input', tmp_path / 'access-*.ndjson.gz',
                        '--output', out, '--cache-dir', cache_dir)
    assert result.returncode == 0, result.stderr
    assert _query(out, 'SELECT count(*), any_value(path) FROM {t}') == [(2, '/a/b')]


@pytest.mark.parametrize('args, message', [
    (['--crawlers', 'googelbot'], b'googelbot'),
    (['--input-missing'], b'error:'),
])
def test_errors_exit_2_without_traceback(tmp_path, cache_dir, args, message):
    src = tmp_path / 'normalized.ndjson'
    _write(src, [_row('2026-12-07T10:00:00Z', GOOGLEBOT_IP)])
    if args == ['--input-missing']:
        args, src = [], tmp_path / 'missing.ndjson'
    result = run_script('enrich_logs.py', '--input', src, '--output',
                        tmp_path / 'out.parquet', '--cache-dir', cache_dir, *args)
    assert result.returncode == 2
    assert message in result.stderr
    assert b'Traceback' not in result.stderr


def test_missing_ranges_fail_instead_of_writing_unverified_data(tmp_path, cache_dir):
    for path in cache_dir.glob('googlebot--*'):
        path.unlink()
    env = {**os.environ, 'https_proxy': 'http://127.0.0.1:9',
           'HTTPS_PROXY': 'http://127.0.0.1:9'}
    src = tmp_path / 'normalized.ndjson'
    _write(src, [_row('2026-12-07T10:00:00Z', GOOGLEBOT_IP)])
    out = tmp_path / 'out.parquet'
    result = run_script('enrich_logs.py', '--input', src, '--output', out,
                        '--cache-dir', cache_dir, env=env)
    assert result.returncode == 2
    assert b'googlebot' in result.stderr
    assert not out.exists()


@pytest.mark.parametrize('ip, expected', [
    ('192.0.2.77', '192.0.2.0'),
    ('2001:db8:1:2:3:4:5:6', '2001:db8:1::'),
    ('::ffff:192.0.2.77', '192.0.2.0'),
    ('garbage', ''),
    ('', ''),
])
def test_anonymize_ip(ip, expected):
    assert enrich_logs.anonymize_ip(ip) == expected
