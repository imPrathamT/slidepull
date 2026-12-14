"""Addendum 4: phone access key, installable web app (manifest + icons), /api/phone-link.

Starlette's TestClient reports its client host as "testclient", which SlidePull treats as loopback
(it can never be a real network address). Phone clients are simulated with client=("192.168.1.20", ...).
"""
from __future__ import annotations

import json
import stat

import pytest
from fastapi.testclient import TestClient

from helpers import make_app

PHONE = ("192.168.1.20", 50123)


@pytest.fixture()
def app(tmp_path):
    from slidepull.api.app import create_app
    return create_app(data_dir=tmp_path / "data", workers=1, listen_host="0.0.0.0")


@pytest.fixture()
def local(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def phone(app):
    with TestClient(app, client=PHONE, follow_redirects=False) as c:
        yield c


def _key(app) -> str:
    return app.state.access_key.get()


# --------------------------------------------------------------------------- key

def test_key_created_once_private_and_persistent(tmp_path):
    from slidepull.api.app import create_app
    data = tmp_path / "data"
    a = create_app(data_dir=data, workers=1)
    assert not (data / "access_key").exists(), "the key is created on first use, not at import"
    k1 = a.state.access_key.get()
    f = data / "access_key"
    assert f.exists() and len(k1) >= 20
    assert stat.S_IMODE(f.stat().st_mode) == 0o600
    b = create_app(data_dir=data, workers=1)
    assert b.state.access_key.get() == k1, "key must survive a restart"
    c = create_app(data_dir=tmp_path / "other", workers=1)
    assert c.state.access_key.get() != k1, "keys must be random"


def test_loopback_detection():
    from slidepull.api.access import is_local_bind, is_loopback
    for h in ("127.0.0.1", "127.0.0.2", "::1", "::ffff:127.0.0.1", "localhost", "testclient"):
        assert is_loopback(h), h
    for h in ("192.168.1.20", "10.0.0.5", "8.8.8.8", "::ffff:192.168.1.2", "", None, "example.com"):
        assert not is_loopback(h), h
    assert is_local_bind("127.0.0.1") and is_local_bind(None) and not is_local_bind("0.0.0.0")


# --------------------------------------------------------------------------- guard

@pytest.mark.parametrize("path", ["/", "/jobs/abc123", "/static/app.js", "/static/index.html",
                                  "/manifest.webmanifest"])
def test_phone_without_key_gets_friendly_page(phone, path):
    r = phone.get(path)
    assert r.status_code == 403, path
    if path in ("/", "/jobs/abc123"):
        assert "text/html" in r.headers["content-type"]
        assert "Open the phone link shown on your Mac" in r.text


@pytest.mark.parametrize("method,path", [("GET", "/api/jobs"), ("GET", "/api/health"), ("POST", "/api/jobs"),
                                         ("GET", "/api/jobs/0123456789abcdef"),
                                         ("GET", "/api/jobs/0123456789abcdef/files/video.mp4"),
                                         ("DELETE", "/api/jobs/0123456789abcdef")])
def test_phone_without_key_api_403_json(phone, method, path):
    r = phone.request(method, path, json={"url": "https://example.com/a.m3u8"} if method == "POST" else None)
    assert r.status_code == 403
    assert r.headers["content-type"].startswith("application/json")
    assert "phone link" in r.json()["error"]


def test_phone_files_of_a_real_job_need_the_key(app, local, phone, videos):
    with open(videos["clean"]["path"], "rb") as f:
        jid = local.post("/api/jobs", files={"file": ("x.mp4", f, "video/mp4")},
                         data={"skip_slides": "true"}).json()["id"]
    from helpers import wait_job
    assert wait_job(local, jid)["status"] == "done"
    url = f"/api/jobs/{jid}/files/video.mp4"
    assert local.get(url).status_code == 200
    assert phone.get(url).status_code == 403
    phone.cookies.set("slidepull_key", _key(app))
    assert phone.get(url).status_code == 200


def test_wrong_key_is_refused(phone):
    r = phone.get("/?key=not-the-key")
    assert r.status_code == 403 and "isn't right" in r.text
    assert "set-cookie" not in r.headers
    assert phone.get("/api/jobs?key=nope").status_code == 403


def test_key_in_url_sets_cookie_and_redirects_without_it(app, phone):
    key = _key(app)
    r = phone.get(f"/jobs/abc?x=1&key={key}")
    assert r.status_code in (302, 303, 307)
    assert r.headers["location"] == "/jobs/abc?x=1"
    ck = r.headers["set-cookie"]
    assert f"slidepull_key={key}" in ck and "HttpOnly" in ck and "SameSite=Lax" in ck
    assert "Max-Age=31536000" in ck and "Path=/" in ck
    r = phone.get("/?key=" + key)
    assert r.headers["location"] == "/"


def test_cookie_lets_the_phone_in(app, phone):
    phone.cookies.set("slidepull_key", _key(app))
    assert phone.get("/").status_code == 200
    assert phone.get("/static/app.js").status_code == 200
    assert phone.get("/api/jobs").status_code == 200
    assert phone.get("/api/health").status_code in (200, 503)


def test_redirect_flow_end_to_end(app):
    with TestClient(app, client=PHONE) as c:  # follows redirects, keeps cookies
        r = c.get("/?key=" + _key(app))
        assert r.status_code == 200 and "Paste your recording" in r.text
        assert str(r.url).endswith("/") and "key=" not in str(r.url)
        assert c.get("/api/jobs").status_code == 200


def test_loopback_never_needs_the_key(local):
    for p in ("/", "/static/app.js", "/api/jobs", "/manifest.webmanifest"):
        assert local.get(p).status_code == 200, p


def test_public_assets_open_to_everyone(phone):
    for p in ("/static/icons/icon-180.png", "/static/icons/icon.svg", "/static/styles.css", "/favicon.ico"):
        assert phone.get(p).status_code == 200, p


# --------------------------------------------------------------------------- phone link

def test_phone_link_is_loopback_only(app, local, phone):
    r = local.get("/api/phone-link")
    assert r.status_code == 200
    d = r.json()
    assert d["enabled"] is True
    for u in d["urls"]:
        assert u.startswith("http://") and u.endswith("/?key=" + _key(app))
    if d["urls"]:
        assert d["qr_svg"].lstrip().startswith("<svg") and d["url"] == d["urls"][0]
    else:
        assert "Wi-Fi" in d["message"]
    assert phone.get("/api/phone-link").status_code == 403
    phone.cookies.set("slidepull_key", _key(app))
    assert phone.get("/api/phone-link").status_code == 403, "even a phone with the key never gets the link"


def test_phone_link_with_lan_ip(app, local, monkeypatch):
    from slidepull.api import access
    monkeypatch.setattr(access, "lan_ipv4s", lambda: ["192.168.1.7", "10.0.0.3"])
    d = local.get("/api/phone-link").json()
    key = _key(app)
    assert d["urls"] == [f"http://192.168.1.7:80/?key={key}", f"http://10.0.0.3:80/?key={key}"]
    assert "<svg" in d["qr_svg"]


def test_phone_link_when_bound_to_loopback(tmp_path):
    from slidepull.api.app import create_app
    a = create_app(data_dir=tmp_path / "d", workers=1, listen_host="127.0.0.1")
    with TestClient(a) as c:
        d = c.get("/api/phone-link").json()
    # Round 5: plain words in the message; the command only as a separate field (shown in a disclosure)
    assert d["enabled"] is False and not d["urls"] and "launcher" in d["message"]
    assert "slidepull serve" not in d["message"] and "0.0.0.0" in d["command"]


def test_qr_svg_encodes_text():
    from slidepull.api.access import qr_svg
    svg = qr_svg("http://192.168.1.7:8000/?key=abc")
    assert svg and svg.lstrip().startswith("<svg") and "path" in svg


# --------------------------------------------------------------------------- installable web app

def test_manifest_served_and_valid(local):
    r = local.get("/manifest.webmanifest")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/manifest+json")
    m = json.loads(r.text)
    assert m["name"] == "SlidePull" and m["short_name"] == "SlidePull"
    assert m["display"] == "standalone" and m["start_url"] == "/"
    assert m["theme_color"].startswith("#") and m["background_color"].startswith("#")
    sizes = {i["sizes"] for i in m["icons"]}
    assert {"192x192", "512x512", "any"} <= sizes
    for icon in m["icons"]:
        res = local.get(icon["src"])
        assert res.status_code == 200, icon["src"]
        if icon["type"] == "image/png":
            from PIL import Image
            import io
            w, h = Image.open(io.BytesIO(res.content)).size
            assert f"{w}x{h}" == icon["sizes"]


def test_manifest_start_url_carries_key_for_phones(app, phone):
    """A home-screen app on iPhone has its own cookie jar, so its start URL brings the key along."""
    phone.cookies.set("slidepull_key", _key(app))
    m = phone.get("/manifest.webmanifest").json()
    assert m["start_url"] == "/?key=" + _key(app)


def test_index_links_icons_and_manifest(local):
    html = local.get("/").text
    assert 'rel="manifest" href="/manifest.webmanifest"' in html
    assert 'rel="apple-touch-icon" href="/static/icons/icon-180.png"' in html
    assert 'href="/static/icons/icon.svg"' in html and 'href="/static/icons/icon-32.png"' in html
    assert 'name="apple-mobile-web-app-capable" content="yes"' in html
    assert 'name="apple-mobile-web-app-title" content="SlidePull"' in html
    assert "apple-mobile-web-app-status-bar-style" in html
    assert "data:image/svg+xml" not in html.split("<body")[0], "inline data: favicon should be gone"
    for p in ("icon-180.png", "icon-192.png", "icon-512.png", "icon-32.png", "icon-1024.png", "icon.svg"):
        assert local.get(f"/static/icons/{p}").status_code == 200


def test_make_app_helper_still_works(tmp_path):
    a = make_app(tmp_path / "x", workers=1)
    with TestClient(a) as c:
        assert c.get("/api/jobs").status_code == 200


# --------------------------------------------------------------------------- security regressions

def _raw(app, path: str, query: str = ""):
    """Send one GET straight to the ASGI app with an exact (unnormalised) path, as
    `curl --path-as-is` would; httpx/TestClient would clean the path up first."""
    import asyncio
    import urllib.parse as up
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET",
             "scheme": "http", "path": up.unquote(path), "raw_path": path.encode(),
             "query_string": query.encode(), "root_path": "", "headers": [(b"host", b"192.168.1.5:8000")],
             "client": PHONE, "server": ("192.168.1.5", 8000)}
    out = {"status": None, "headers": {}, "body": b""}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(msg):
        if msg["type"] == "http.response.start":
            out["status"] = msg["status"]
            out["headers"] = {k.decode().lower(): v.decode("latin-1") for k, v in msg["headers"]}
        elif msg["type"] == "http.response.body":
            out["body"] += msg.get("body", b"")

    asyncio.run(app(scope, receive, send))
    return out


@pytest.mark.parametrize("path", ["//evil.example/", "///evil.example/x", "/\\evil.example/", "/\\/evil.example/"])
def test_forbidden_form_action_stays_on_site(app, path):
    import re
    r = _raw(app, path)
    assert r["status"] == 403
    action = re.search(r'action="([^"]*)"', r["body"].decode()).group(1)
    assert action.startswith("/") and not action.startswith("//") and "\\" not in action, action


@pytest.mark.parametrize("path", ["//evil.example/x", "/\\evil.example/x", "///evil.example/x"])
def test_key_redirect_stays_on_site(app, path):
    r = _raw(app, path, f"a=1&key={_key(app)}")
    assert r["status"] == 303
    loc = r["headers"]["location"]
    assert loc.startswith("/") and not loc.startswith("//") and "\\" not in loc, loc
    assert loc == "/evil.example/x?a=1", loc


def test_safe_local_path_unit():
    from slidepull.api.access import safe_local_path
    assert safe_local_path("//evil.example/x") == "/evil.example/x"
    assert safe_local_path("/\\evil.example") == "/evil.example"
    assert safe_local_path("/jobs/a b") == "/jobs/a%20b"
    assert safe_local_path("/x\r\nSet-Cookie: a=b") == "/xSet-Cookie:%20a=b"
    assert safe_local_path("") == "/"


@pytest.mark.parametrize("path", ["/static/icons/../app.js", "/static/styles.css/../index.html",
                                  "/static/icons/%2e%2e/app.js", "/static/icons/..%2fapp.js",
                                  "/static/icons/%252e%252e/app.js", "/static/icons//../app.js",
                                  "/static//icons/../index.html", "/static/icons/./../app.js",
                                  "/favicon.ico/../static/app.js", "/static/icons/sub/icon.svg"])
def test_public_prefix_cannot_be_escaped(app, path):
    r = _raw(app, path)
    assert r["status"] in (403, 404), f"{path} -> {r['status']}"
    assert _raw(app, "/static/icons/icon-180.png")["status"] == 200


def test_is_public_unit():
    from slidepull.api.access import is_public
    assert is_public("/static/icons/icon-180.png") and is_public("/static/styles.css") and is_public("/favicon.ico")
    for p in ("/static/icons/", "/static/icons/../app.js", "/static/icons/%2e%2e/app.js", "/static/app.js",
              "/static/icons/.hidden", "/static/styles.css/x", "//static/styles.css"):
        assert not is_public(p), p
