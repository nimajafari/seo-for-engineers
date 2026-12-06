"""Shared fixtures: load the hyphenated scripts as modules, and serve
Google's IP range lists from a local HTTP server so no test touches
the network."""

from __future__ import annotations

import http.server
import importlib.util
import json
import sys
import threading
from pathlib import Path

import pytest

CHAPTER = Path(__file__).resolve().parent.parent

# Small stand-ins for Google's published lists.
COMMON = {"prefixes": [{"ipv4Prefix": "66.249.64.0/19"}, {"ipv6Prefix": "2001:4860:4801:10::/64"}]}
SPECIAL = {"prefixes": [{"ipv4Prefix": "108.177.2.0/24"}]}
USER_TRIGGERED_GOOGLE = {"prefixes": [{"ipv4Prefix": "142.250.32.0/24"}]}
RANGE_BODIES = {
    "common-crawlers": COMMON,
    "special-crawlers": SPECIAL,
    "user-triggered-fetchers-google": USER_TRIGGERED_GOOGLE,
}

GOOGLEBOT_UA = "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
SMARTPHONE_UA = (
    "Mozilla/5.0 (Linux; Android 6.0.1; Nexus 5X Build/MMB29P) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Mobile Safari/537.36 "
    "(compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
)


def load_script(filename: str, module_name: str):
    spec = importlib.util.spec_from_file_location(module_name, CHAPTER / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def combined(ip="66.249.66.1", request="GET / HTTP/1.1", status=200, size=1234,
             ua=GOOGLEBOT_UA, rtime="0.120", referer="-") -> str:
    """One NCSA combined log line with the response time appended."""
    line = f'{ip} - - [05/Dec/2026:10:00:00 +0000] "{request}" {status} {size} "{referer}" "{ua}"'
    return f"{line} {rtime}\n" if rtime is not None else line + "\n"


def run_main(module, monkeypatch, capsys, *argv) -> tuple[int, str, str]:
    """Run a script's main() from the command line; return (exit code,
    stdout, stderr). Exit code 0 when main() returns None."""
    monkeypatch.setattr(sys, "argv", ["script", *argv])
    try:
        code = module.main()
    except SystemExit as exc:
        code = exc.code
    captured = capsys.readouterr()
    return code or 0, captured.out, captured.err


class RangeServer:
    def __init__(self, port: int):
        self.port = port
        self.bodies: dict[str, bytes] = {
            f"/{name}.json": json.dumps(body).encode() for name, body in RANGE_BODIES.items()
        }
        self.status = 200
        self.requests: list[str] = []

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"


@pytest.fixture
def range_server():
    holder: dict[str, RangeServer] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            server = holder["server"]
            server.requests.append(self.path)
            body = server.bodies.get(self.path)
            status = server.status if body is not None else 404
            body = body if status == 200 else b"error"
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    holder["server"] = RangeServer(httpd.server_address[1])
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield holder["server"]
    httpd.shutdown()
    httpd.server_close()
