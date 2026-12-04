"""Shared fixtures: load the hyphenated scripts as modules, and serve
pages from a local HTTP server so no test touches the network."""

from __future__ import annotations

import http.server
import importlib.util
import json
import socket
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

import pytest

CHAPTER = Path(__file__).resolve().parent.parent
SITEMAP_NS = "http://www.sitemaps.org/schemas/sitemap/0.9"


def load_script(filename: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, CHAPTER / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def urlset(*entries, ns: str = SITEMAP_NS) -> str:
    """entries are locs, or (loc, lastmod) pairs."""
    items = []
    for entry in entries:
        loc, lastmod = entry if isinstance(entry, tuple) else (entry, None)
        extra = f"<lastmod>{lastmod}</lastmod>" if lastmod else ""
        items.append(f"<url><loc>{loc}</loc>{extra}</url>")
    xmlns = f' xmlns="{ns}"' if ns else ""
    return f'<?xml version="1.0" encoding="UTF-8"?><urlset{xmlns}>{"".join(items)}</urlset>'


def sitemapindex(*locs) -> str:
    items = "".join(f"<sitemap><loc>{loc}</loc></sitemap>" for loc in locs)
    return f'<?xml version="1.0" encoding="UTF-8"?><sitemapindex xmlns="{SITEMAP_NS}">{items}</sitemapindex>'


def page(main: str = "hello", head: str = "") -> str:
    return f"<!doctype html><html><head>{head}</head><body><nav>menu</nav><main>{main}</main></body></html>"


def closed_port_url(path: str = "/") -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}{path}"


def run_main(module, monkeypatch, capsys, *argv) -> tuple[int, dict | None]:
    """Run a script's main() and return (exit code, parsed JSON report)."""
    monkeypatch.setattr(sys, "argv", ["script", *argv])
    try:
        code = module.main()
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr().out
    try:
        return code, json.loads(out)
    except ValueError:
        return code, None


@dataclass
class Route:
    status: int = 200
    body: str | bytes = ""
    headers: list[tuple[str, str]] = field(default_factory=list)


class Site:
    def __init__(self, port: int):
        self.port = port
        self.base = f"http://127.0.0.1:{port}"
        self.routes: dict[tuple[str | None, str], Route] = {}
        # Every (host, path) requested, in order, so tests can count fetches.
        self.requests: list[tuple[str, str]] = []

    def url(self, path: str, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"

    def add(self, path: str, body: str | bytes = "", status: int = 200,
            content_type: str = "text/html; charset=utf-8", host: str | None = None,
            headers=()) -> str:
        """Serve path. With host, only for requests to that host name
        (127.0.0.1 and localhost reach the same server)."""
        self.routes[(host, path)] = Route(status, body, [("Content-Type", content_type), *headers])
        return self.url(path, host or "127.0.0.1")

    def xml(self, path: str, body: str | bytes, **kw) -> str:
        return self.add(path, body, content_type="application/xml", **kw)

    def redirect(self, path: str, location: str, status: int = 301, host: str | None = None) -> str:
        return self.add(path, "", status, host=host, headers=[("Location", location)])


@pytest.fixture
def site():
    holder: dict[str, Site] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            s = holder["site"]
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            s.requests.append((host, self.path))
            route = s.routes.get((host, self.path)) or s.routes.get((None, self.path)) or Route(404, "<h1>404</h1>")
            body = route.body.encode() if isinstance(route.body, str) else route.body
            self.send_response(route.status)
            for key, value in route.headers:
                self.send_header(key, value)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    holder["site"] = Site(httpd.server_address[1])
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield holder["site"]
    httpd.shutdown()
    httpd.server_close()
