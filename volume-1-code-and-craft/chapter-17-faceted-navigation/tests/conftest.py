"""Fixtures for the offline unit tests: a local HTTP server, and a
facet registry that each test starts empty and leaves as it found it."""

from __future__ import annotations

import http.server
import threading
from dataclasses import dataclass, field

import pytest

import facet_classifier


@dataclass
class Route:
    status: int = 200
    body: bytes = b""
    headers: list[tuple[str, str]] = field(default_factory=list)


class Site:
    def __init__(self, port: int):
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.routes: dict[str, Route] = {}

    def add(self, path: str, body: str | bytes = b"", status: int = 200,
            content_type: str = "text/html", headers=()) -> str:
        """Serve path (including its query string); return its URL."""
        body = body.encode() if isinstance(body, str) else body
        self.routes[path] = Route(status, body, [("Content-Type", content_type), *headers])
        return self.base + path


@pytest.fixture
def site():
    holder: dict[str, Site] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            route = holder["site"].routes.get(self.path) or Route(404, b"not found")
            self.send_response(route.status)
            for key, value in route.headers:
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(route.body)))
            self.end_headers()
            self.wfile.write(route.body)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    holder["site"] = Site(httpd.server_address[1])
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield holder["site"]
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture(autouse=True)
def empty_registry(monkeypatch):
    monkeypatch.setattr(facet_classifier, "_INDEXABLE_COMBINATIONS", {})
