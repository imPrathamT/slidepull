"""Session fixtures: synthetic webinar fixtures + a local HLS HTTP server.

Server routes (all under http://127.0.0.1:<port>/):
  /<path>                 static files from tests/.cache/www
  /cookie/<path>          same files, but 403 unless the request carries Cookie: session=abc123
  /expired/<path>         always 403      /unauth/<path>  always 401      /gone/<path>  always 410
  /segexpired/<path>      playlists served, every .ts segment -> 403
  /keyexpired/<path>      playlists + segments served, every .key -> 403
  /html/<path>            served as text/html (a login page, not a playlist)
Every request is logged (method, path, headers) so tests can count segment fetches.
"""
from __future__ import annotations

import http.server
import importlib.util
import sys
import threading
from pathlib import Path
from urllib.parse import urlsplit

import pytest

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
for p in (str(ROOT), str(TESTS)):
    if p not in sys.path:
        sys.path.insert(0, p)


def _load_make_fixtures():
    spec = importlib.util.spec_from_file_location("slidepull_test_make_fixtures",
                                                  TESTS / "fixtures" / "make_fixtures.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


make_fixtures = _load_make_fixtures()


@pytest.fixture(scope="session")
def fx():
    """Dict describing every generated fixture (see make_fixtures._info)."""
    return make_fixtures.ensure_fixtures()


@pytest.fixture(scope="session")
def videos(fx):
    return fx["videos"]


# --------------------------------------------------------------------------- HTTP server

class _Handler(http.server.SimpleHTTPRequestHandler):
    extensions_map = {**http.server.SimpleHTTPRequestHandler.extensions_map,
                      ".m3u8": "application/vnd.apple.mpegurl", ".ts": "video/mp2t",
                      ".key": "application/octet-stream", ".mp4": "video/mp4"}

    def log_message(self, *a):  # keep test output clean
        pass

    def _record(self):
        with self.server.lock:
            self.server.log.append({"method": self.command, "path": self.path,
                                    "headers": {k.lower(): v for k, v in self.headers.items()}})

    def _route(self):
        self._record()
        path = urlsplit(self.path).path
        parts = path.lstrip("/").split("/", 1)
        head, rest = parts[0], (parts[1] if len(parts) > 1 else "")
        query = urlsplit(self.path).query
        rewritten = "/" + rest + (("?" + query) if query else "")
        if head in ("expired", "unauth", "gone"):
            self.send_error({"expired": 403, "unauth": 401, "gone": 410}[head])
            return False
        if head == "cookie":
            if "session=abc123" not in (self.headers.get("Cookie") or ""):
                self.send_error(403, "login required")
                return False
            self.path = rewritten
        elif head == "segexpired":
            if rest.endswith(".ts"):
                self.send_error(403, "segment link expired")
                return False
            self.path = rewritten
        elif head == "keyexpired":
            if rest.endswith(".key"):
                self.send_error(403, "key link expired")
                return False
            self.path = rewritten
        elif head == "html":
            f = Path(self.directory) / "html" / rest
            if not f.is_file():
                self.send_error(404)
                return False
            body = f.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self.command == "GET":
                self.wfile.write(body)
            return False
        return True

    def do_GET(self):
        if self._route():
            super().do_GET()

    def do_HEAD(self):
        if self._route():
            super().do_HEAD()


class HLSServer:
    def __init__(self, www: Path):
        handler = lambda *a, **kw: _Handler(*a, directory=str(www), **kw)  # noqa: E731
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        self.httpd.log = []
        self.httpd.lock = threading.Lock()
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.www = www
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def url(self, path: str) -> str:
        return self.base + "/" + path.lstrip("/")

    @property
    def log(self):
        with self.httpd.lock:
            return list(self.httpd.log)

    def requests(self, prefix="", suffix=""):
        return [r for r in self.log if urlsplit(r["path"]).path.startswith(prefix)
                and urlsplit(r["path"]).path.endswith(suffix)]

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture(scope="session")
def server(fx):
    s = HLSServer(Path(fx["www"]))
    yield s
    s.close()


@pytest.fixture(scope="session")
def media_url(server):
    return server.url("/media/index.m3u8")
