"""Phone access: a secret key for every client that isn't this computer.

SlidePull has no user accounts. Requests from loopback (this Mac) are always
allowed. Anything else (a phone on the same Wi-Fi) must present the access
key once, as ``?key=...`` on any URL: the guard then sets an HttpOnly cookie
(valid ~1 year) and redirects to the same URL without the key. Without a
valid key, pages get a friendly 403 page and the API a 403 JSON error.

The key is random, created on first use and stored in ``<data dir>/access_key``
(mode 0600). Delete that file to revoke every phone.

Note for tests: Starlette's TestClient reports the client host as
``"testclient"``; that can never be a real network address, so it is treated
as loopback. Tests of the guard pass ``client=("192.168.1.20", 50000)``.
"""

from __future__ import annotations

import hmac
import html
import io
import ipaddress
import json
import os
import secrets
import socket
import threading
import urllib.parse
from pathlib import Path

COOKIE = "slidepull_key"
COOKIE_MAX_AGE = 365 * 24 * 3600
KEY_FILE = "access_key"
LOOPBACK_NAMES = {"localhost", "testclient"}
#: Paths anyone may fetch (nothing secret): the 403 page's stylesheet and the app icons.
PUBLIC_FILES = ("/static/styles.css", "/favicon.ico", "/api/health")
PUBLIC_DIR = "/static/icons/"
PUBLIC_DIRS = ("/static/icons/", "/static/fonts/")


def is_public(path: str) -> bool:
    """Exact public files, or one plain file name directly in /static/icons/. The path is
    percent-decoded (again) first; anything with '..', a backslash or an empty segment is
    never public."""
    p = urllib.parse.unquote(path or "")
    if "\\" in p or "\x00" in p:
        return False
    segs = p.split("/")
    if any(seg in ("..", ".") for seg in segs) or "//" in p:
        return False
    if p in PUBLIC_FILES:
        return True
    for d in PUBLIC_DIRS:
        if p.startswith(d):
            name = p[len(d):]
            return bool(name) and "/" not in name and not name.startswith(".")
    return False


def safe_local_path(path: str) -> str:
    """A same-site path for a redirect Location or a form action: exactly one leading '/',
    no backslashes or control characters (so '//evil.example/' or '/\\evil.example' can't
    point off-site), percent-encoded."""
    p = (path or "").replace("\\", "/")
    p = "".join(ch for ch in p if ch >= " " and ch != "\x7f")
    p = "/" + p.lstrip("/")
    return urllib.parse.quote(p, safe="/-._~!$&'()*+,;=:@")


def cloud_mode() -> bool:
    """Hosted on a server (SLIDEPULL_CLOUD=1): no request is trusted for being local,
    because a proxy in front of the app can make every visitor look like loopback."""
    return os.environ.get("SLIDEPULL_CLOUD") == "1"


def is_loopback(host: str | None) -> bool:
    if cloud_mode():
        return False
    if not host:
        return False
    if host in LOOPBACK_NAMES:
        return True
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip.is_loopback


def is_local_bind(host: str | None) -> bool:
    """Is the server listening on loopback only (so phones can't reach it)?"""
    return host is None or host in ("localhost",) or is_loopback(host)


class AccessKey:
    """The access key, created lazily (so merely importing the app writes nothing)."""

    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / KEY_FILE
        self._key: str | None = None
        self._lock = threading.Lock()

    def get(self) -> str:
        with self._lock:
            if self._key:
                return self._key
            env_key = os.environ.get("SLIDEPULL_ACCESS_KEY", "").strip()
            if len(env_key) >= 16:  # hosted: a fixed key from the environment, never written to disk
                self._key = env_key
                return env_key
            try:
                key = self.path.read_text(encoding="utf-8").strip()
            except OSError:
                key = ""
            if len(key) < 16:
                key = secrets.token_urlsafe(18)
                self.path.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(key + "\n")
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
            self._key = key
            return key

    def matches(self, value: str | None) -> bool:
        return bool(value) and hmac.compare_digest(str(value).encode(), self.get().encode())


# --------------------------------------------------------------------------- #
# Network helpers
# --------------------------------------------------------------------------- #
def _private_v4(addr: str) -> bool:
    try:
        ip = ipaddress.IPv4Address(addr)
    except ValueError:
        return False
    return any(ip in net for net in _LAN_NETS)


_LAN_NETS = [ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]


def lan_ipv4s() -> list[str]:
    """This computer's private IPv4 addresses, the one with the default route first."""
    found: list[str] = []
    try:  # UDP "connect" sends nothing; it just picks the outgoing interface
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            found.append(s.getsockname()[0])
    except OSError:
        pass
    for name in (socket.gethostname(), socket.getfqdn()):
        try:
            for info in socket.getaddrinfo(name, None, socket.AF_INET):
                found.append(info[4][0])
        except OSError:
            continue
    out: list[str] = []
    for a in found:
        if _private_v4(a) and a not in out:
            out.append(a)
    return out


def phone_urls(port: int, key: str, ips: list[str] | None = None) -> list[str]:
    ips = lan_ipv4s() if ips is None else ips
    return [f"http://{ip}:{port}/?key={urllib.parse.quote(key)}" for ip in ips]


def qr_svg(text: str) -> str | None:
    """QR code of ``text`` as an SVG document (segno; None if it isn't installed)."""
    try:
        import segno
    except ImportError:
        return None
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=6, border=2, xmldecl=False,
                                      dark="#000000", light="#FFFFFF")
    return buf.getvalue().decode("utf-8")


# --------------------------------------------------------------------------- #
# ASGI guard
# --------------------------------------------------------------------------- #
FORBIDDEN_JSON = ("This device isn't allowed yet. Open the phone link shown on your Mac "
                  "(Home → Use on your phone) once, then try again.")

FORBIDDEN_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>SlidePull · Open the phone link</title>
<link rel="stylesheet" href="/static/styles.css">
<link rel="apple-touch-icon" href="/static/icons/icon-180.png">
<link rel="icon" type="image/svg+xml" href="/static/icons/icon.svg">
</head><body>
<main class="locked">
  <img src="/static/icons/icon-192.png" alt="" width="64" height="64" class="locked-icon">
  <h1>Open the phone link shown on your Mac</h1>
  <p class="muted">SlidePull runs on your Mac. To use it from this phone, open SlidePull on the Mac,
  look for <strong>Use on your phone</strong> on the home page, and scan the code or open that link here.
  The Terminal window that started SlidePull shows the link too.</p>
  <form class="locked-form" method="get" action="{action}">
    <label for="key">Or type the access key</label>
    <div class="locked-row">
      <input id="key" name="key" autocomplete="off" autocapitalize="off" spellcheck="false" required>
      <button type="submit" class="btn-mint">Continue</button>
    </div>
  </form>
  {wrong}
</main>
</body></html>
"""


def _cookie_value(headers: list[tuple[bytes, bytes]]) -> str | None:
    for name, value in headers:
        if name == b"cookie":
            for part in value.decode("latin-1").split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE:
                    return urllib.parse.unquote(v)
    return None


class AccessGuard:
    """Pure ASGI middleware (keeps Server-Sent Events streaming untouched)."""

    def __init__(self, app, key: AccessKey):
        self.app = app
        self.key = key

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        if os.environ.get("SLIDEPULL_PUBLIC") == "1":  # hosted for anyone with the link: no key
            return await self.app(scope, receive, send)
        client = scope.get("client") or (None, None)
        if is_loopback(client[0]):
            scope.setdefault("state", {})["slidepull_trusted"] = "loopback"
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if is_public(path):
            return await self.app(scope, receive, send)
        query = urllib.parse.parse_qsl(scope.get("query_string", b"").decode("latin-1"),
                                       keep_blank_values=True)
        given = next((v for k, v in query if k == "key"), None)
        if given is not None:
            if self.key.matches(given):
                if scope["type"] == "http" and scope.get("method") in ("GET", "HEAD"):
                    rest = urllib.parse.urlencode([(k, v) for k, v in query if k != "key"])
                    return await _redirect(send, safe_local_path(path) + (f"?{rest}" if rest else ""),
                                           self.key.get())
                scope.setdefault("state", {})["slidepull_trusted"] = "key"
                return await self.app(scope, receive, send)
            return await _forbidden(send, path, wrong=True)
        if self.key.matches(_cookie_value(scope.get("headers") or [])):
            scope.setdefault("state", {})["slidepull_trusted"] = "cookie"
            return await self.app(scope, receive, send)
        if scope["type"] == "websocket":
            return await send({"type": "websocket.close", "code": 1008})
        return await _forbidden(send, path, wrong=False)


def _set_cookie(key: str) -> bytes:
    return (f"{COOKIE}={urllib.parse.quote(key)}; Max-Age={COOKIE_MAX_AGE}; Path=/; HttpOnly; "
            "SameSite=Lax").encode("latin-1")


async def _redirect(send, location: str, key: str):
    await send({"type": "http.response.start", "status": 303, "headers": [
        (b"location", (location or "/").encode("latin-1")),
        (b"set-cookie", _set_cookie(key)),
        (b"cache-control", b"no-store"),
        (b"content-length", b"0"),
    ]})
    await send({"type": "http.response.body", "body": b""})


async def _forbidden(send, path: str, wrong: bool):
    if path.startswith("/api/"):
        body = json.dumps({"error": "That access key isn't right. Open the phone link shown on your Mac again."
                           if wrong else FORBIDDEN_JSON}).encode()
        ctype = b"application/json"
    else:
        note = ('<p class="locked-wrong" role="alert">That key isn\'t right. Copy it again from your Mac.</p>'
                if wrong else "")
        body = FORBIDDEN_PAGE.replace("{action}", html.escape(safe_local_path(path), quote=True)) \
            .replace("{wrong}", note).encode("utf-8")
        ctype = b"text/html; charset=utf-8"
    await send({"type": "http.response.start", "status": 403, "headers": [
        (b"content-type", ctype), (b"cache-control", b"no-store"),
        (b"content-length", str(len(body)).encode()),
    ]})
    await send({"type": "http.response.body", "body": body})
