"""verify_crawler.py: the registry, range fetching and caching, IP
classification, and the CLI's spoofing summary."""

from __future__ import annotations

import json
import os
import time

import pytest
from conftest import (
    APPLEBOT_IP,
    APPLEBOT_UA,
    CLAUDEBOT_IP,
    CLAUDEBOT_UA,
    GOOGLEBOT_IP,
    GOOGLEBOT_IPV6,
    GOOGLEBOT_UA,
    UNKNOWN_IP,
    ranges_doc,
    run_script,
    seed_cache,
)

import verify_crawler as VC

# --- Registry ------------------------------------------------------------

def test_registry_urls_are_current_https_and_unique():
    urls = [u for c in VC._CRAWLER_DEFS for u in c.ranges_urls]
    assert all(u.startswith('https://') for u in urls)
    assert len(urls) == len(set(urls))
    # Google moved its lists; the old /search/apis/ipranges/ paths
    # only redirect now.
    assert not any('/search/apis/ipranges/' in u for u in urls)
    # Every registered crawler has a published list (Apple and
    # Anthropic both publish one).
    assert all(c.ranges_urls for c in VC._CRAWLER_DEFS)


def test_cache_paths_are_unique_per_url(tmp_path):
    paths = {VC.cache_path(tmp_path, c.name, u)
             for c in VC._CRAWLER_DEFS for u in c.ranges_urls}
    assert len(paths) == sum(len(c.ranges_urls) for c in VC._CRAWLER_DEFS)


def test_google_image_crawlers_are_common_crawlers():
    crawlers = {c.name: c for c in VC._CRAWLER_DEFS}
    assert VC.ua_claims_any_crawler('Googlebot-Image/1.0', crawlers) == 'googlebot'
    assert VC.ua_claims_any_crawler(
        'Mozilla/5.0 (compatible; AdsBot-Google)', crawlers) == 'special-crawlers'


# --- Classification -----------------------------------------------------

@pytest.fixture
def crawlers(cache_dir):
    return VC.load_all_crawlers(cache_dir=cache_dir, strict=True)


@pytest.mark.parametrize('ip, expected', [
    (GOOGLEBOT_IP, 'googlebot'),
    (GOOGLEBOT_IPV6, 'googlebot'),
    (f'::ffff:{GOOGLEBOT_IP}', 'googlebot'),   # dual-stack listener
    (f'[{GOOGLEBOT_IPV6}]', 'googlebot'),
    (APPLEBOT_IP, 'applebot'),
    (CLAUDEBOT_IP, 'claudebot'),
    (UNKNOWN_IP, None),
    ('not-an-ip', None),
    ('', None),
])
def test_classify_ip(crawlers, ip, expected):
    assert VC.classify_ip(ip, crawlers) == expected
    assert VC.make_classifier(crawlers)(ip) == expected


def test_unknown_crawler_name_is_an_error(cache_dir):
    with pytest.raises(ValueError, match='googelbot'):
        VC.load_all_crawlers(['googelbot'], cache_dir=cache_dir)


def test_filter_loads_only_named_crawlers(cache_dir):
    loaded = VC.load_all_crawlers([' GoogleBot', 'bingbot '], cache_dir=cache_dir)
    assert list(loaded) == ['googlebot', 'bingbot']


# --- Fetching and caching -----------------------------------------------

@pytest.fixture
def local_registry(site, monkeypatch):
    """Point the registry at the local server: one crawler, one list."""
    url = site.add('/bots.json', ranges_doc(['198.51.100.0/24']))
    monkeypatch.setattr(VC, '_CRAWLER_DEFS', (
        VC.Crawler('testbot', 'search', ('TestBot',), (url,)),))
    monkeypatch.setattr(VC, 'CRAWLER_NAMES', ('testbot',))
    monkeypatch.setattr(VC, 'FETCH_TIMEOUT_SECONDS', 1)
    return site, url


def test_fetch_writes_cache_and_fresh_cache_skips_network(local_registry, tmp_path):
    site, url = local_registry
    loaded = VC.load_all_crawlers(cache_dir=tmp_path)
    assert VC.classify_ip('198.51.100.7', loaded) == 'testbot'
    assert len(site.routes['/bots.json'].hits) == 1
    assert site.routes['/bots.json'].hits[0].startswith('VerifyCrawler/')
    assert json.loads(VC.cache_path(tmp_path, 'testbot', url).read_text())
    VC.load_all_crawlers(cache_dir=tmp_path)
    assert len(site.routes['/bots.json'].hits) == 1


@pytest.mark.parametrize('failure', ['http_500', 'not_json', 'no_prefixes',
                                     'stalled_body'])
def test_stale_cache_is_used_when_the_fetch_fails(local_registry, tmp_path,
                                                  failure, capsys):
    site, url = local_registry
    cache = VC.cache_path(tmp_path, 'testbot', url)
    cache.write_text(json.dumps(ranges_doc(['192.0.2.0/24'])))
    old = time.time() - 3 * VC.CACHE_TTL_SECONDS
    os.utime(cache, (old, old))
    if failure == 'http_500':
        site.add('/bots.json', '{}', status=500)
    elif failure == 'not_json':
        site.add('/bots.json', '<html>blocked</html>')
    elif failure == 'no_prefixes':
        site.add('/bots.json', {'error': 'rate limited'})
    else:
        # Headers arrive, then the body times out: a TimeoutError from
        # read(), not a URLError from urlopen().
        site.add('/bots.json', ranges_doc(['198.51.100.0/24']),
                 stall_after_headers=3)
    loaded = VC.load_all_crawlers(cache_dir=tmp_path, strict=True)
    assert VC.classify_ip('192.0.2.1', loaded) == 'testbot'
    assert 'using the cached copy' in capsys.readouterr().err


def test_no_cache_and_no_network_raises_when_strict(local_registry, tmp_path):
    site, _ = local_registry
    site.add('/bots.json', '{}', status=503)
    with pytest.raises(VC.RangesUnavailable, match='testbot'):
        VC.load_all_crawlers(cache_dir=tmp_path, strict=True)
    loaded = VC.load_all_crawlers(cache_dir=tmp_path, strict=False)
    assert loaded['testbot'].networks == []
    assert not loaded['testbot'].verifiable


def test_corrupt_cache_is_refetched(local_registry, tmp_path):
    _, url = local_registry
    cache = VC.cache_path(tmp_path, 'testbot', url)
    cache.write_text('[1, 2')
    loaded = VC.load_all_crawlers(cache_dir=tmp_path, strict=True)
    assert VC.classify_ip('198.51.100.7', loaded) == 'testbot'


# --- CLI -----------------------------------------------------------------

def _log_line(ip: str, ua: str) -> str:
    return (f'{ip} - - [07/Dec/2026:10:00:00 +0000] "GET / HTTP/1.1" 200 1 '
            f'"-" "{ua}"')


@pytest.fixture
def access_log(tmp_path):
    path = tmp_path / 'access.log'
    path.write_text('\n'.join([
        _log_line(GOOGLEBOT_IP, GOOGLEBOT_UA),
        _log_line(f'::ffff:{GOOGLEBOT_IP}', GOOGLEBOT_UA),
        _log_line(APPLEBOT_IP, APPLEBOT_UA),
        _log_line(CLAUDEBOT_IP, CLAUDEBOT_UA),
        _log_line(UNKNOWN_IP, GOOGLEBOT_UA),
        _log_line(UNKNOWN_IP, 'Mozilla/5.0 Safari'),
        'garbage',
    ]) + '\n')
    return path


def test_cli_verifies_and_flags_spoofs(access_log, cache_dir):
    result = run_script('verify_crawler.py', '--input', access_log,
                        '--cache-dir', cache_dir)
    assert result.returncode == 0, result.stderr
    records = [json.loads(x) for x in result.stdout.decode().splitlines()]
    assert [r['verified_crawler'] for r in records] == [
        'googlebot', 'googlebot', 'applebot', 'claudebot']
    assert records[3]['crawler_purpose'] == 'ai_training'
    err = result.stderr.decode()
    assert 'total parsed:              6' in err
    assert 'unparseable:               1' in err
    spoofed = err.split('spoofed')[1]
    assert 'googlebot' in spoofed and 'applebot' not in spoofed


def test_cli_reports_unloaded_crawlers_as_unverifiable_not_spoofed(
        access_log, tmp_path):
    # Apple's list is missing: genuine Applebot traffic gets no verdict
    # rather than being called spoofed.
    cache = seed_cache(tmp_path / 'ranges')
    for path in cache.glob('applebot--*'):
        path.unlink()
    env = {**os.environ, 'https_proxy': 'http://127.0.0.1:9',
           'HTTPS_PROXY': 'http://127.0.0.1:9'}
    strict = run_script('verify_crawler.py', '--input', access_log,
                        '--cache-dir', cache, '--summary-only', env=env)
    assert strict.returncode == 2
    assert b'applebot' in strict.stderr
    lenient = run_script('verify_crawler.py', '--input', access_log,
                         '--cache-dir', cache, '--summary-only',
                         '--allow-missing-ranges', env=env)
    assert lenient.returncode == 0, lenient.stderr
    err = lenient.stderr.decode()
    assert 'applebot' not in err.split('spoofed')[1].split('unverifiable')[0]
    assert 'applebot' in err.split('unverifiable (')[1]


@pytest.mark.parametrize('args', [
    ['--crawlers', 'googelbot'],
    ['--input-missing'],
])
def test_cli_usage_errors_exit_2(access_log, cache_dir, args):
    if args == ['--input-missing']:
        args = []
        access_log = access_log.with_name('missing.log')
    result = run_script('verify_crawler.py', '--input', access_log,
                        '--cache-dir', cache_dir, *args)
    assert result.returncode == 2
    assert b'Traceback' not in result.stderr
