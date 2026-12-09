"""Fixtures: the chapter directory on sys.path and a local HTTP
server for the audit script and the CMS contract validator."""

from __future__ import annotations

import http.server
import json
import subprocess
import sys
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

import pytest

CHAPTER = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(CHAPTER))


@dataclass
class Route:
    status: int = 200
    body: bytes = b''
    headers: list[tuple[str, str]] = field(default_factory=list)


class Site:
    def __init__(self, port: int):
        self.base = f'http://127.0.0.1:{port}'
        self.routes: dict[str, Route] = {}
        self.graphql: Callable[[dict], dict] | None = None
        self.requests: list[tuple[str, str, dict | None]] = []
        self.user_agents: list[str] = []

    def add(self, path: str, body: str | bytes | dict = b'', status: int = 200,
            headers=(), content_type: str = 'text/html; charset=utf-8') -> str:
        if isinstance(body, dict):
            body, content_type = json.dumps(body), 'application/json'
        if isinstance(body, str):
            body = body.encode()
        self.routes[path] = Route(status, body,
                                  [('Content-Type', content_type), *headers])
        return self.base + path


@pytest.fixture
def site():
    holder: dict[str, Site] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def _send(self, route: Route):
            self.send_response(route.status)
            for key, value in route.headers:
                self.send_header(key, value)
            self.send_header('Content-Length', str(len(route.body)))
            self.end_headers()
            self.wfile.write(route.body)

        def do_GET(self):
            site = holder['site']
            site.requests.append(('GET', self.path, None))
            site.user_agents.append(self.headers.get('User-Agent', ''))
            self._send(site.routes.get(self.path) or Route(404, b'not found'))

        def do_POST(self):
            site = holder['site']
            payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            site.requests.append(('POST', self.path, payload))
            body = json.dumps(site.graphql(payload)).encode()
            self._send(Route(200, body, [('Content-Type', 'application/json')]))

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    holder['site'] = Site(httpd.server_address[1])
    threading.Thread(target=httpd.serve_forever,
                     kwargs={'poll_interval': 0.05}, daemon=True).start()
    yield holder['site']
    httpd.shutdown()
    httpd.server_close()


def run_script(name: str, *args, stdin: str | None = None,
               cwd=None) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, str(CHAPTER / name), *map(str, args)],
        check=False, input=stdin, capture_output=True, text=True,
        cwd=cwd or CHAPTER, timeout=60,
    )
