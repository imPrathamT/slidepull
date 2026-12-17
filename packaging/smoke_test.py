"""Quick end-to-end checks used by the app build (works on macOS, Windows and Linux).

    python packaging/smoke_test.py source      # `python -m slidepull serve` + `slidepull slides`
    python packaging/smoke_test.py app PATH     # the built app, headless (no window, no browser)

ffmpeg: set SLIDEPULL_FFMPEG_DIR (e.g. packaging/bin) or have it on PATH.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_health(port: int, timeout: float = 60) -> dict:
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=2) as r:
                return json.loads(r.read())
        except Exception:
            time.sleep(0.5)
    raise SystemExit(f"no /api/health on port {port} after {timeout}s")


def make_clip(path: Path) -> None:
    """A 12 s video with three different 'slides' (plain pictures, no fonts needed)."""
    from PIL import Image, ImageDraw
    from slidepull.core.probe import ffmpeg_bin
    tmp = path.parent
    colours = [((255, 255, 255), (37, 99, 235)), ((250, 250, 245), (220, 60, 60)), ((245, 250, 245), (30, 150, 80))]
    inputs = []
    for i, (bg, fg) in enumerate(colours):
        img = Image.new("RGB", (640, 360), bg)
        d = ImageDraw.Draw(img)
        d.rectangle([40, 40, 600, 90], fill=fg)
        for k in range(i + 2):
            d.rectangle([60, 130 + 50 * k, 420 - 40 * k, 160 + 50 * k], fill=(60, 60, 60))
        p = tmp / f"s{i}.png"
        img.save(p)
        inputs += ["-loop", "1", "-t", "4", "-i", str(p)]
    cmd = [ffmpeg_bin(), "-y", "-hide_banner", "-loglevel", "error", *inputs,
           "-filter_complex", "[0:v][1:v][2:v]concat=n=3:v=1:a=0,format=yuv420p[v]", "-map", "[v]",
           "-r", "10", "-c:v", "libx264", "-preset", "ultrafast", str(path)]
    subprocess.run(cmd, check=True)


def _upload(port: int, path: Path, fields: dict) -> str:
    boundary = "----slidepull-smoke"
    parts = []
    for k, v in fields.items():
        parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
                 "Content-Type: video/mp4\r\n\r\n".encode() + path.read_bytes() + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/jobs", data=b"".join(parts), method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())["id"]


def check_job_pptx(port: int, td: Path) -> None:
    """A real job through the running app: 3 slides, saved as a PowerPoint (and a PDF)."""
    clip = td / "clip.mp4"
    make_clip(clip)
    jid = _upload(port, clip, {"export_formats": "both"})
    t0 = time.time()
    while time.time() - t0 < 180:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/jobs/{jid}", timeout=10) as r:
            st = json.loads(r.read())
        if st["status"] in ("done", "failed"):
            break
        time.sleep(1)
    assert st["status"] == "done", st
    assert st["result"]["slide_count"] == 3, st["result"]["slide_count"]
    for fmt in ("pptx", "pdf"):
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{st['result'][fmt + '_url']}", timeout=30) as r:
            data = r.read()
        assert data[:4] == (b"PK\x03\x04" if fmt == "pptx" else b"%PDF"), fmt
        (td / f"out.{fmt}").write_bytes(data)
    from pptx import Presentation
    assert len(Presentation(str(td / "out.pptx")).slides) == 3
    print("app: job done, 3 slides, PowerPoint + PDF downloaded")


def check_source() -> None:
    port = free_port()
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        srv = subprocess.Popen([sys.executable, "-m", "slidepull", "serve", "--port", str(port),
                                "--data-dir", str(td / "data")])
        try:
            h = wait_health(port)
            assert h.get("ok"), h
            print("serve: /api/health ok, ffmpeg", h.get("ffmpeg"))
        finally:
            srv.terminate()
            srv.wait(30)
        clip = td / "clip.mp4"
        make_clip(clip)
        out = subprocess.run([sys.executable, "-m", "slidepull", "slides", str(clip), "-o", str(td / "out"),
                              "--json", "-q", "--format", "both"], capture_output=True, text=True)
        print(out.stdout[-400:], out.stderr[-800:])
        assert out.returncode == 0, out.returncode
        n = len(json.loads(out.stdout)["slides"])
        assert n == 3, f"expected 3 slides, got {n}"
        assert (td / "out" / "slides.pptx").exists() and (td / "out" / "slides.pdf").exists()
        print("slides: found", n, "(PDF + PowerPoint)")


def check_app(exe: str) -> None:
    port = free_port()
    with tempfile.TemporaryDirectory() as td:
        env = {**os.environ, "SLIDEPULL_DATA_DIR": str(Path(td) / "data"), "SLIDEPULL_NO_WINDOW": "1",
               "SLIDEPULL_NO_BROWSER": "1", "SLIDEPULL_PORT": str(port)}
        env.pop("SLIDEPULL_FFMPEG_DIR", None)  # the app must find its own bundled ffmpeg
        # ... and not a system copy: hide every PATH folder that has ffmpeg (runners ship one).
        import shutil
        env["PATH"] = os.pathsep.join(d for d in env.get("PATH", "").split(os.pathsep)
                                      if d and not shutil.which("ffmpeg", path=d))
        app = subprocess.Popen([exe], env=env)
        try:
            h = wait_health(port, 120)
            assert h.get("ok") and h.get("ffmpeg"), h
            print("app: /api/health ok, bundled ffmpeg", h.get("ffmpeg"))
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=5) as r:
                assert b"SlidePull" in r.read()
            print("app: UI served")
            check_job_pptx(port, Path(td))
        finally:
            app.terminate()
            try:
                app.wait(30)
            except subprocess.TimeoutExpired:
                app.kill()


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else "source"
    if what == "app":
        check_app(sys.argv[2])
    else:
        check_source()
    print("smoke test passed")
