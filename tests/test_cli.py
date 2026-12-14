"""cli.py — SPEC 'cli.py — slidepull'. Runs the console-script entry point slidepull.cli:main in a subprocess.

Exit codes: 0 ok, 2 bad input, 3 DRM, 4 access denied, 5 conversion failed; errors print a friendly
message and never a traceback.
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
import zipfile
from pathlib import Path

import pytest

from helpers import CLI_BOOT, ROOT, duration_of, run_cli


def _no_traceback(r):
    assert "Traceback (most recent call last)" not in r.stderr + r.stdout, f"traceback printed:\n{r.stderr[-2000:]}"


def _err(r, code):
    assert r.returncode == code, f"exit {r.returncode}, expected {code}\nstdout:{r.stdout[-800:]}\nstderr:{r.stderr[-1500:]}"
    _no_traceback(r)
    assert (r.stderr + r.stdout).strip(), "error exit without any message"


def _ok(r):
    assert r.returncode == 0, f"exit {r.returncode}\nstdout:{r.stdout[-800:]}\nstderr:{r.stderr[-2000:]}"
    _no_traceback(r)
    assert r.stdout.strip(), "a final summary is expected on stdout"


# --------------------------------------------------------------------------- convert

def test_cli_convert_url(server, tmp_path):
    out = tmp_path / "out.mp4"
    r = run_cli("convert", server.url("/media/index.m3u8"), "-o", out)
    _ok(r)
    assert duration_of(out) == pytest.approx(48.0, abs=1.0)


def test_cli_convert_with_cookie_header(server, tmp_path):
    out = tmp_path / "out.mp4"
    r = run_cli("convert", server.url("/cookie/media/index.m3u8"), "-o", out, "-H", "Cookie: session=abc123",
                "-H", "X-Test: 1")
    _ok(r)
    assert out.is_file()


def test_cli_convert_without_cookie_exit_4(server, tmp_path):
    _err(run_cli("convert", server.url("/cookie/media/index.m3u8"), "-o", tmp_path / "o.mp4"), 4)


def test_cli_convert_403_exit_4(server, tmp_path):
    _err(run_cli("convert", server.url("/expired/media/index.m3u8"), "-o", tmp_path / "o.mp4"), 4)


def test_cli_convert_drm_exit_3(server, tmp_path):
    before = len(server.requests("/drm/", ".ts"))
    r = run_cli("convert", server.url("/drm/sample_aes.m3u8"), "-o", tmp_path / "o.mp4")
    _err(r, 3)
    assert "drm" in (r.stderr + r.stdout).lower()
    assert len(server.requests("/drm/", ".ts")) == before


def test_cli_convert_missing_file_exit_2(tmp_path):
    _err(run_cli("convert", tmp_path / "nope.m3u8", "-o", tmp_path / "o.mp4"), 2)


def test_cli_convert_not_a_playlist_exit_2(server, tmp_path):
    _err(run_cli("convert", server.url("/html/page.m3u8"), "-o", tmp_path / "o.mp4"), 2)


def test_cli_convert_ffmpeg_failure_exit_5(server, tmp_path):
    _err(run_cli("convert", server.url("/garbage/index.m3u8"), "-o", tmp_path / "o.mp4"), 5)


# --------------------------------------------------------------------------- slides

def test_cli_slides(videos, tmp_path):
    out = tmp_path / "deck"  # does not exist yet
    _ok(run_cli("slides", videos["clean"]["path"], "-o", out))
    pngs = sorted(out.rglob("slide_*.png"))
    manifest = json.loads(next(out.rglob("slides.json")).read_text())
    assert pngs and len(pngs) == len(manifest["slides"])
    assert next(out.rglob("slides.pdf")).is_file()


def test_cli_slides_all_flags_accepted(videos, tmp_path):
    out = tmp_path / "deck"
    r = run_cli("slides", videos["webcam"]["path"], "-o", out, "--sensitivity", "0.6", "--sample-fps", "2",
                "--min-stable", "1.0", "--no-dedupe", "--no-auto-mask", "--ignore", "0.72,0.72,0.28,0.28",
                "--ignore", "0,0,0.05,0.05", "--crop", "0,0,1,1")
    _ok(r)
    assert list(out.rglob("slide_*.png"))


def test_cli_slides_missing_video_exit_2(tmp_path):
    _err(run_cli("slides", tmp_path / "missing.mp4", "-o", tmp_path / "deck"), 2)


def test_cli_slides_not_a_video_exit_2(fx, tmp_path):
    _err(run_cli("slides", Path(fx["misc"]) / "notes.txt", "-o", tmp_path / "deck"), 2)


# --------------------------------------------------------------------------- run

def test_cli_run(server, tmp_path):
    out = tmp_path / "job"
    _ok(run_cli("run", server.url("/media/index.m3u8"), "-o", out))
    assert (out / "video.mp4").is_file()
    with zipfile.ZipFile(out / "slides.zip") as z:
        names = [Path(n).name for n in z.namelist()]
    assert "slides.pdf" in names and "slides.json" in names and any(n.startswith("slide_") for n in names)


def test_cli_run_with_header_and_slide_flags(server, tmp_path):
    out = tmp_path / "job"
    r = run_cli("run", server.url("/cookie/media/index.m3u8"), "-o", out, "-H", "Cookie: session=abc123",
                "--sensitivity", "0.5", "--sample-fps", "1", "--min-stable", "1.5", "--no-dedupe")
    _ok(r)
    assert (out / "video.mp4").is_file() and (out / "slides.zip").is_file()


def test_cli_run_drm_exit_3(server, tmp_path):
    _err(run_cli("run", server.url("/drm/master.m3u8"), "-o", tmp_path / "job"), 3)


def test_cli_run_403_exit_4(server, tmp_path):
    _err(run_cli("run", server.url("/gone/media/index.m3u8"), "-o", tmp_path / "job"), 4)


def test_cli_run_bad_input_exit_2(fx, tmp_path):
    _err(run_cli("run", Path(fx["misc"]) / "not_a_playlist.m3u8", "-o", tmp_path / "job"), 2)


def test_cli_run_conversion_failed_exit_5(server, tmp_path):
    _err(run_cli("run", server.url("/garbage/index.m3u8"), "-o", tmp_path / "job"), 5)


# --------------------------------------------------------------------------- serve

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_cli_serve_health(tmp_path):
    port = _free_port()
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    p = subprocess.Popen([sys.executable, "-c", CLI_BOOT, "serve", "--host", "127.0.0.1", "--port", str(port),
                          "--data-dir", str(tmp_path / "data")], cwd=ROOT, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.time() + 30
        body = None
        while time.time() < deadline:
            if p.poll() is not None:
                break
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                    body = json.loads(r.read())
                    break
            except OSError:
                time.sleep(0.3)
        assert body is not None, f"server did not come up (rc={p.poll()}): {p.stderr.read().decode()[-1500:] if p.poll() is not None else ''}"
        assert body.get("ok") is True and isinstance(body.get("ffmpeg"), str) and body["ffmpeg"]
    finally:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
