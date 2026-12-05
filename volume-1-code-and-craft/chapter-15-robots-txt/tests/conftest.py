"""Shared fixtures: load the hyphenated scripts as modules, and serve
robots.txt files from a local HTTP server so no test touches the
network."""

from __future__ import annotations

import http.server
import importlib.util
import json
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

import pytest

CHAPTER = Path(__file__).resolve().parent.parent


def load_script(filename: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, CHAPTER / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def run_main(module, monkeypatch, capsys, *argv) -> tuple[int, dict | None, str]:
    """Run a script's main(); return (exit code, JSON report, stderr)."""
    monkeypatch.setattr(sys, "argv", ["script", *argv])
    try:
        code = module.main()
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    try:
        report = json.loads(captured.out)
    except ValueError:
        report = None
    return code, report, captured.err


@dataclass
class Route:
    status: int = 200
    body: bytes = b""
    headers: list[tuple[str, str]] = field(default_factory=list)


class Site:
    def __init__(self, port: int):
        self.port = port
        self.routes: dict[tuple[str | None, str], Route] = {}

    def url(self, path: str, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"

    def add(self, path, body: str | bytes = b"", status: int = 200,
            content_type: str | None = "text/plain", host: str | None = None, headers=()) -> str:
        """Serve path; with host, only for requests to that host name
        (127.0.0.1 and localhost reach the same server)."""
        body = body.encode() if isinstance(body, str) else body
        hdrs = ([("Content-Type", content_type)] if content_type else []) + list(headers)
        self.routes[(host, path)] = Route(status, body, hdrs)
        return self.url(path, host or "127.0.0.1")

    def redirect(self, path, location, host: str | None = None, status: int = 301) -> str:
        return self.add(path, status=status, content_type=None, host=host, headers=[("Location", location)])


@pytest.fixture
def site():
    holder: dict[str, Site] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            s = holder["site"]
            host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            route = s.routes.get((host, self.path)) or s.routes.get((None, self.path)) or Route(404, b"not found")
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
