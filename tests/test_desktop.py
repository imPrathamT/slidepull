"""The desktop app shell (slidepull/desktop.py) and the bundled-ffmpeg lookup (Addendum 7)."""
from __future__ import annotations

import json
import os
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

import pytest

from slidepull import desktop


# --------------------------------------------------------------------------- places

def test_user_data_dir_per_os(tmp_path):
    home = tmp_path / "home"
    assert desktop.user_data_dir("darwin", {}, home) == home / "Library" / "Application Support" / "SlidePull"
    assert desktop.user_data_dir("win32", {"APPDATA": r"C:\Users\a\AppData\Roaming"}, home) == \
        Path(r"C:\Users\a\AppData\Roaming") / "SlidePull"
    assert desktop.user_data_dir("win32", {}, home) == home / "AppData" / "Roaming" / "SlidePull"
    assert desktop.user_data_dir("linux", {}, home) == home / ".local" / "share" / "SlidePull"
    assert desktop.user_data_dir("linux", {"XDG_DATA_HOME": "/x/data"}, home) == Path("/x/data/SlidePull")
    for plat in ("darwin", "win32", "linux"):
        assert desktop.user_data_dir(plat, {"SLIDEPULL_DATA_DIR": str(tmp_path / "d")}, home) == tmp_path / "d"


def _fake_tool(d: Path, name: str) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    p = d / (name + (".exe" if os.name == "nt" else ""))
    p.write_text("#!/bin/sh\necho fake\n")
    p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return p


def test_find_tool_prefers_bundled_copy(tmp_path, monkeypatch):
    from slidepull.core import probe
    fake = _fake_tool(tmp_path / "bin", "ffprobe")
    monkeypatch.setenv("SLIDEPULL_FFMPEG_DIR", str(tmp_path / "bin"))
    assert probe.find_tool("ffprobe") == str(fake)
    assert probe.ffprobe_bin() == str(fake)
    # not bundled -> PATH
    assert probe.find_tool("ffmpeg") == __import__("shutil").which("ffmpeg")


def test_find_tool_in_pyinstaller_and_app_bundle(tmp_path, monkeypatch):
    from slidepull.core import probe
    monkeypatch.delenv("SLIDEPULL_FFMPEG_DIR", raising=False)
    meipass = tmp_path / "_internal"
    fake = _fake_tool(meipass / "bin", "ffmpeg")
    monkeypatch.setattr(sys, "_MEIPASS", str(meipass), raising=False)
    assert probe.find_tool("ffmpeg") == str(fake)
    monkeypatch.delattr(sys, "_MEIPASS")
    # a macOS .app: Contents/MacOS/SlidePull + Contents/Frameworks/bin/ffmpeg
    app = tmp_path / "SlidePull.app" / "Contents"
    exe = app / "MacOS" / "SlidePull"
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    fake2 = _fake_tool(app / "Frameworks" / "bin", "ffmpeg")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))
    assert probe.find_tool("ffmpeg") == str(fake2)
    assert app / "Resources" / "bin" in probe.bundled_tool_dirs()


def test_every_core_ffmpeg_call_goes_through_the_helper():
    """No core module may spawn a bare 'ffmpeg'/'ffprobe' (the packaged app ships its own)."""
    root = Path(__file__).resolve().parent.parent / "slidepull"
    bad = []
    for f in root.rglob("*.py"):
        text = f.read_text()
        for needle in ('["ffmpeg"', "['ffmpeg'", '["ffprobe"', "['ffprobe'", '"ffmpeg", "-', '"ffprobe", "-'):
            if needle in text:
                bad.append(f"{f.name}: {needle}")
    assert not bad, bad


# --------------------------------------------------------------------------- ports / instance

def test_find_free_port_skips_busy():
    with socket.socket() as s:
        s.bind(("0.0.0.0", 0))
        s.listen()
        busy = s.getsockname()[1]
        got = desktop.find_free_port(busy)
        assert got != busy and desktop.port_free(got)


def _serve(app, port):
    import uvicorn
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    assert desktop.wait_healthy(port, 20)
    return srv, th


def test_single_instance_detection_and_focus(tmp_path):
    from slidepull.api.app import create_app
    data = tmp_path / "data"
    data.mkdir()
    assert desktop.running_instance(data) is None
    port = desktop.find_free_port(18431, "127.0.0.1")
    desktop.write_instance(data, port)
    assert desktop.running_instance(data) is None, "a stale instance.json must not count"
    app = create_app(data_dir=data, workers=1)
    focused = []
    srv, th = _serve(app, port)
    try:
        assert desktop.running_instance(data) == port
        assert desktop.ask_to_focus(port) is False, "no window -> 404 -> not focused"
        app.state.on_focus = lambda: focused.append(1)
        assert desktop.ask_to_focus(port) is True and focused == [1]
    finally:
        srv.should_exit = True
        th.join(10)
    desktop.clear_instance(data)
    assert not desktop.instance_file(data).exists()


def test_focus_endpoint_is_loopback_only(tmp_path):
    from fastapi.testclient import TestClient

    from slidepull.api.app import create_app
    app = create_app(data_dir=tmp_path / "d", workers=1)
    app.state.on_focus = lambda: None
    with TestClient(app, client=("192.168.1.20", 5000)) as c:
        c.cookies.set("slidepull_key", app.state.access_key.get())
        assert c.post("/api/app/focus").status_code == 403


# --------------------------------------------------------------------------- downloads in the window

class _Win:
    def __init__(self, answer):
        self.answer = answer
        self.asked = []

    def create_file_dialog(self, kind, directory="", save_filename=""):
        self.asked.append((kind, save_filename))
        return self.answer


def test_save_file_copies_job_files(tmp_path, monkeypatch):
    from slidepull.api.jobs import Job, JobStore
    monkeypatch.setitem(sys.modules, "webview", types.SimpleNamespace(SAVE_DIALOG=30))
    store = JobStore(tmp_path / "data", 1)
    jid, jdir = store.new_job_dir()
    (jdir / "slides").mkdir()
    (jdir / "slides" / "slides.pdf").write_bytes(b"%PDF-1.4 test")
    (jdir / "video.mp4").write_bytes(b"mp4")
    store.add(Job(jid, jdir, title="Demo"))
    dest = tmp_path / "out" / "Demo-slides.pdf"
    dest.parent.mkdir()
    win = _Win(str(dest))
    api = desktop.DesktopApi(store, [win])
    res = api.save_file(jid, "slides/slides.pdf", "Demo-slides.pdf")
    assert res == {"ok": True, "path": str(dest)} and dest.read_bytes() == b"%PDF-1.4 test"
    assert win.asked == [(30, "Demo-slides.pdf")]
    res = api.save_file(jid, "mp4", "")  # a kind name works too
    assert res["ok"] and dest.read_bytes() == b"mp4"
    win.answer = None
    assert api.save_file(jid, "pdf")["cancelled"] is True
    for bad in ("../job.json", "job.json", "/etc/passwd", "slides/../../x", "..\\x", "nope.pdf"):
        assert api.save_file(jid, bad)["ok"] is False, bad
    assert api.save_file("0123456789abcdef", "pdf")["ok"] is False
    store.shutdown()


# --------------------------------------------------------------------------- the whole app, headless

def _launch(env):
    return subprocess.Popen([sys.executable, "-m", "slidepull.desktop"], env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM], ids=["ctrl-c", "sigterm"])
def test_desktop_main_headless_browser_fallback(tmp_path, sig):
    """No native window (SLIDEPULL_NO_WINDOW) and no browser: serves, is single-instance, quits on Ctrl+C."""
    import httpx
    port = desktop.find_free_port(18520)
    env = {**os.environ, "SLIDEPULL_DATA_DIR": str(tmp_path / "data"), "SLIDEPULL_NO_WINDOW": "1",
           "SLIDEPULL_NO_BROWSER": "1", "SLIDEPULL_PORT": str(port)}
    p = _launch(env)
    try:
        line = ""
        t0 = time.time()
        while "running at" not in line and time.time() - t0 < 30:
            line = p.stdout.readline()
        assert "running at" in line, line
        port = int(line.rsplit(":", 1)[1].strip("/\n "))
        r = httpx.get(f"http://127.0.0.1:{port}/api/health", trust_env=False)
        assert r.status_code == 200 and r.json()["ok"]
        rec = json.loads((tmp_path / "data" / "instance.json").read_text())
        assert rec["port"] == port and rec["pid"] == p.pid
        assert (tmp_path / "data" / "slidepull.log").exists()
        # phone access is on by default: the server listens beyond loopback and asks for the key
        assert httpx.get(f"http://127.0.0.1:{port}/api/phone-link", trust_env=False).json()["enabled"] is True
        second = subprocess.run([sys.executable, "-m", "slidepull.desktop"], env=env, capture_output=True,
                                text=True, timeout=30)
        assert second.returncode == 0 and "already running" in second.stdout
    finally:
        p.send_signal(sig)
        try:
            p.wait(20)
        except subprocess.TimeoutExpired:
            p.kill()
    assert p.returncode == 0
    assert not (tmp_path / "data" / "instance.json").exists()
