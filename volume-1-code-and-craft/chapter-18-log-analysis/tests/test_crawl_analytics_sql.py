"""crawl_analytics.sql: each query runs on DuckDB against a synthetic
enriched_logs table and returns the documented answer."""

from __future__ import annotations

import re

import duckdb
import pytest
from conftest import CHAPTER

SQL = (CHAPTER / 'crawl_analytics.sql').read_text()


def query(n: int) -> str:
    """The text of '-- Query n, ...' up to the next query."""
    parts = re.split(r'^-- Query (\d+),', SQL, flags=re.MULTILINE)
    queries = dict(zip(map(int, parts[1::2]), parts[2::2], strict=True))
    return '--' + queries[n]


def test_file_has_six_queries():
    assert len(re.findall(r'^-- Query \d+,', SQL, flags=re.MULTILINE)) == 6


@pytest.fixture
def con():
    con = duckdb.connect()
    con.execute("SET TimeZone = 'UTC'")
    con.execute("""
        CREATE TABLE enriched_logs (
            timestamp TIMESTAMP, remote_addr VARCHAR, method VARCHAR,
            host VARCHAR, uri VARCHAR, path VARCHAR, status INTEGER,
            bytes_sent BIGINT, user_agent VARCHAR, request_time DOUBLE,
            verified_crawler VARCHAR, crawler_purpose VARCHAR,
            verified_googlebot BOOLEAN)
    """)
    return con


def add(con, uri: str, *, days_ago: float = 1, status: int = 200,
        request_time: float | None = 0.1, googlebot: bool = True,
        repeat: int = 1) -> None:
    path = uri.split('?')[0]
    con.executemany(
        "INSERT INTO enriched_logs VALUES (CAST(now() AS TIMESTAMP) - "
        "to_microseconds(CAST(? * 86400e6 AS BIGINT)), '66.249.66.0', 'GET', "
        "'www.example.com', ?, ?, ?, 10, 'Googlebot/2.1', ?, ?, ?, ?)",
        [[days_ago, uri, path, status, request_time,
          'googlebot' if googlebot else '', 'search' if googlebot else '',
          googlebot]] * repeat)


def run(con, n: int) -> list[dict]:
    cursor = con.execute(query(n))
    names = [d[0] for d in cursor.description]
    return [dict(zip(names, row, strict=True)) for row in cursor.fetchall()]


def test_query_1_crawl_frequency(con):
    add(con, '/a', repeat=3)
    add(con, '/a', days_ago=40)            # outside the window
    add(con, '/b', status=404)              # not a 200
    add(con, '/c', googlebot=False)         # not Googlebot
    rows = run(con, 1)
    assert [(r['path'], r['crawl_count']) for r in rows] == [('/a', 3)]
    assert rows[0]['days_since_last_crawl'] in (1, 2)


def test_query_2_status_distribution(con):
    add(con, '/a', repeat=3)
    add(con, '/b', status=500)
    rows = run(con, 2)
    by_status = {r['status']: r['pct_of_day'] for r in rows}
    assert sum(by_status.values()) == pytest.approx(100)
    assert by_status[500] in (25.0, 50.0, 100.0)


def test_query_3_home_page_is_depth_0(con):
    add(con, '/')
    add(con, '/shoes')
    add(con, '/shoes/red/')
    rows = run(con, 3)
    assert [(r['depth'], r['unique_urls']) for r in rows] == [
        (0, 1), (1, 1), (2, 1)]


def test_query_4_percentiles_run_on_duckdb(con):
    for ms in range(1, 101):
        add(con, f'/p{ms}', days_ago=0.01, request_time=ms / 1000)
    add(con, '/no-timing', days_ago=0.01, request_time=None)
    rows = run(con, 4)
    assert sum(r['requests'] for r in rows) == 100
    if len(rows) == 1:
        assert rows[0]['p50'] == pytest.approx(0.05, abs=0.01)
        assert rows[0]['p99'] == pytest.approx(0.099, abs=0.01)


def test_query_5_parameter_proliferation(con):
    for i in range(60):
        add(con, f'/search?q={i}')
    add(con, '/search', repeat=40)
    add(con, '/clean', repeat=200)
    rows = run(con, 5)
    assert len(rows) == 1
    row = rows[0]
    assert row['path'] == '/search'
    assert row['total_crawls'] == 100
    assert row['parameterized_crawls'] == 60
    # The 40 bare /search hits are not a parameter combination.
    assert row['unique_parameter_combinations'] == 60
    assert row['pct_parameterized'] == 60


def test_query_5_threshold_ignores_bare_requests(con):
    for i in range(50):
        add(con, f'/list?page={i}')
    add(con, '/list')
    assert run(con, 5) == []


def test_query_6_uses_the_latest_sitemap_snapshot(con):
    con.execute("""
        CREATE TABLE sitemap_snapshot AS
        SELECT * FROM (VALUES
            ('/crawled', CURRENT_DATE - 1),
            ('/stale', CURRENT_DATE - 1),
            ('/old-only', CURRENT_DATE - 2)
        ) t(path, snapshot_date)
    """)
    add(con, '/crawled')
    add(con, '/stale', days_ago=45)
    rows = run(con, 6)
    assert rows == [{'uncrawled_path': '/stale'}]
