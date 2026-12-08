"""Shared fixtures: the chapter directory on sys.path, a local HTTP
server for IP-range fetches, and a pre-seeded range cache so the
pipeline runs with no network access."""

from __future__ import annotations

import contextlib
import http.server
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

import pytest

CHAPTER = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CHAPTER))

import verify_crawler  # noqa: E402

# Test networks per crawler; the addresses below sit inside them.
TEST_PREFIXES = {
    'googlebot': ['66.249.64.0/19', '2001:4860:4801:10::/64'],
    'special-crawlers': ['66.249.90.0/24'],
    'user-triggered-fetchers': ['34.98.136.0/24'],
    'bingbot': ['157.55.39.0/24'],
    'gptbot': ['20.171.206.0/24'],
    'oai_searchbot': ['20.42.10.176/28'],
    'chatgpt_user': ['23.98.142.176/28'],
    'claudebot': ['216.73.216.0/22'],
    'applebot': ['17.241.208.0/24'],
}

GOOGLEBOT_IP = '66.249.66.1'
GOOGLEBOT_IPV6 = '2001:4860:4801:10::1'
BINGBOT_IP = '157.55.39.10'
APPLEBOT_IP = '17.241.208.161'
CLAUDEBOT_IP = '216.73.216.12'
UNKNOWN_IP = '203.0.113.9'

GOOGLEBOT_UA = ('Mozilla/5.0 (compatible; Googlebot/2.1; '
                '+http://www.google.com/bot.html)')
APPLEBOT_UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
               'AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 '
               'Safari/605.1.15 (Applebot/0.1; +http://www.apple.com/go/applebot)')
CLAUDEBOT_UA = ('Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; '
                'compatible; ClaudeBot/1.0; +claudebot@anthropic.com)')


def ranges_doc(prefixes: list[str]) -> dict:
    return {
        'creationTime': '2026-12-01T00:00:00.000000',
        'prefixes': [
            {'ipv6Prefix' if ':' in p else 'ipv4Prefix': p} for p in prefixes
        ],
    }


def seed_cache(cache_dir: Path, prefixes=None, age_seconds: float = 0) -> Path:
    """Write a cache entry for every registry URL, as if fetched
    age_seconds ago. Each crawler's prefixes go in its first list."""
    prefixes = TEST_PREFIXES if prefixes is None else prefixes
    cache_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.time() - age_seconds
    for crawler in verify_crawler._CRAWLER_DEFS:
        for i, url in enumerate(crawler.ranges_urls):
            path = verify_crawler.cache_path(cache_dir, crawler.name, url)
            nets = prefixes.get(crawler.name, []) if i == 0 else []
            path.write_text(json.dumps(ranges_doc(nets)))
            os.utime(path, (stamp, stamp))
    return cache_dir


@pytest.fixture
def cache_dir(tmp_path) -> Path:
    return seed_cache(tmp_path / 'ranges')


def run_script(name: str, *args, env=None, stdin: bytes | None = None,
               cwd=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CHAPTER / name), *map(str, args)],
        check=False, input=stdin, capture_output=True, env=env, cwd=cwd,
        timeout=120,
    )


@dataclass
class Route:
    status: int = 200
    body: bytes = b''
    stall_after_headers: float = 0.0
    hits: list = field(default_factory=list)


class Site:
    def __init__(self, port: int):
        self.base = f'http://127.0.0.1:{port}'
        self.routes: dict[str, Route] = {}

    def add(self, path: str, body, status: int = 200,
            stall_after_headers: float = 0.0) -> str:
        if not isinstance(body, bytes):
            body = (body if isinstance(body, str) else json.dumps(body)).encode()
        self.routes[path] = Route(status, body, stall_after_headers)
        return self.base + path


@pytest.fixture
def site():
    holder: dict[str, Site] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            route = holder['site'].routes.get(self.path) or Route(404, b'{}')
            route.hits.append(self.headers.get('User-Agent'))
            self.send_response(route.status)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(route.body)))
            self.end_headers()
            if route.stall_after_headers:
                self.wfile.flush()
                time.sleep(route.stall_after_headers)
            with contextlib.suppress(OSError):
                self.wfile.write(route.body)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    httpd.daemon_threads = True
    holder['site'] = Site(httpd.server_address[1])
    threading.Thread(target=httpd.serve_forever,
                     kwargs={'poll_interval': 0.05}, daemon=True).start()
    yield holder['site']
    httpd.shutdown()
    httpd.server_close()
