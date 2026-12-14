"""Shared helpers for the SlidePull functional tests (black-box: only the SPEC'd public API)."""
from __future__ import annotations

import json
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

TESTS = Path(__file__).resolve().parent
ROOT = TESTS.parent
TOL = 1.5  # seconds, SPEC acceptance tolerance on slide start times
MIN_PR = 0.95


# --------------------------------------------------------------------------- media probing

def ffprobe(path) -> dict:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
                         capture_output=True, text=True)
    assert out.returncode == 0, f"ffprobe failed on {path}: {out.stderr[-500:]}"
    return json.loads(out.stdout)


def streams(path, kind):
    return [s for s in ffprobe(path)["streams"] if s.get("codec_type") == kind]


def duration_of(path) -> float:
    return float(ffprobe(path)["format"]["duration"])


def extinf_sum(playlist: Path) -> float:
    tot = 0.0
    for ln in Path(playlist).read_text().splitlines():
        if ln.startswith("#EXTINF:"):
            tot += float(ln[len("#EXTINF:"):].split(",")[0])
    return tot


def segment_count(playlist: Path) -> int:
    return sum(1 for ln in Path(playlist).read_text().splitlines() if ln.startswith("#EXTINF:"))


def grab_gray(video, t: float, w=320, h=180) -> np.ndarray:
    """Decode one frame at time t (accurate seek), grayscale, resized to w x h."""
    cmd = ["ffmpeg", "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", str(video), "-frames:v", "1",
           "-vf", f"scale={w}:{h}:flags=area,format=gray", "-f", "rawvideo", "-"]
    out = subprocess.run(cmd, capture_output=True)
    assert out.returncode == 0 and len(out.stdout) == w * h, \
        f"could not grab frame at {t:.2f}s from {video}: {out.stderr[-300:]!r}"
    return np.frombuffer(out.stdout, np.uint8).reshape(h, w)


def load_gray(path, w=320, h=180) -> np.ndarray:
    from PIL import Image
    im = Image.open(path).convert("L").resize((w, h), Image.BILINEAR)
    return np.asarray(im, dtype=np.uint8)


def frame_distance(a: np.ndarray, b: np.ndarray) -> float:
    """Fraction of pixels that differ clearly (robust to small overlays like cursor/webcam)."""
    return float((np.abs(a.astype(np.int16) - b.astype(np.int16)) > 40).mean())


def dominant_freq(path, seconds=8) -> float:
    cmd = ["ffmpeg", "-v", "error", "-i", str(path), "-vn", "-ac", "1", "-ar", "8000", "-t", str(seconds),
           "-f", "s16le", "-"]
    raw = subprocess.run(cmd, capture_output=True, check=True).stdout
    x = np.frombuffer(raw, np.int16).astype(np.float32)
    assert len(x) > 8000, "no audio decoded"
    spec = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    freqs = np.fft.rfftfreq(len(x), 1 / 8000)
    return float(freqs[int(np.argmax(spec[1:]) + 1)])


def frame_md5s(path, n=40) -> list[str]:
    out = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-map", "0:v:0", "-frames:v", str(n),
                          "-f", "framemd5", "-"], capture_output=True, text=True, check=True).stdout
    return [ln.split(",")[-1].strip() for ln in out.splitlines() if ln and not ln.startswith("#")]


def mp4_top_level_boxes(path) -> list[str]:
    boxes = []
    with open(path, "rb") as f:
        size_total = os.fstat(f.fileno()).st_size
        pos = 0
        while pos + 8 <= size_total:
            f.seek(pos)
            hdr = f.read(8)
            size, typ = struct.unpack(">I4s", hdr)
            if size == 1:
                size = struct.unpack(">Q", f.read(8))[0]
            elif size == 0:
                size = size_total - pos
            boxes.append(typ.decode("latin-1"))
            if size < 8:
                break
            pos += size
    return boxes


def png_size(path) -> tuple[int, int]:
    from PIL import Image
    with Image.open(path) as im:
        return im.size


def pdf_page_count(path) -> int:
    try:
        import pypdf
        return len(pypdf.PdfReader(str(path)).pages)
    except ImportError:  # pragma: no cover - fallback per brief
        import re
        data = Path(path).read_bytes()
        return len(re.findall(rb"/Type\s*/Page(?!s)", data))


# --------------------------------------------------------------------------- slide matching

def match_times(expected, detected, tol=TOL):
    """One-to-one greedy matching by closest distance within tol. Returns list of (i_exp, j_det)."""
    pairs = sorted((abs(e - d), i, j) for i, e in enumerate(expected) for j, d in enumerate(detected)
                   if abs(e - d) <= tol + 1e-9)
    ue, ud, out = set(), set(), []
    for _, i, j in pairs:
        if i in ue or j in ud:
            continue
        ue.add(i)
        ud.add(j)
        out.append((i, j))
    return sorted(out)


def precision_recall(expected, detected, tol=TOL):
    m = match_times(expected, detected, tol)
    p = len(m) / len(detected) if detected else 0.0
    r = len(m) / len(expected) if expected else 1.0
    return p, r, m


def pr_table(name, expected, slides, tol=TOL, extra="") -> str:
    detected = [s.start for s in slides]
    p, r, m = precision_recall(expected, detected, tol)
    me = {i: j for i, j in m}
    md = {j: i for i, j in m}
    rows = []
    for i, e in enumerate(expected):
        if i in me:
            s = slides[me[i]]
            rows.append((e, f"{e:8.2f}  {s.start:8.2f}  {s.capture_time:8.2f}  {s.score:6.3f}  ok"))
        else:
            rows.append((e, f"{e:8.2f}  {'-':>8}  {'-':>8}  {'-':>6}  MISSED"))
    for j, s in enumerate(slides):
        if j not in md:
            rows.append((s.start, f"{'-':>8}  {s.start:8.2f}  {s.capture_time:8.2f}  {s.score:6.3f}  EXTRA"))
    rows.sort(key=lambda x: x[0])
    head = (f"\nfixture '{name}' {extra}: precision={p:.2f} recall={r:.2f} "
            f"(need >= {MIN_PR}, tol ±{tol}s) expected={len(expected)} detected={len(slides)}\n"
            f"{'expected':>8}  {'detected':>8}  {'capture':>8}  {'score':>6}  status\n")
    return head + "\n".join(r for _, r in rows) + "\n"


# --------------------------------------------------------------------------- CLI

CLI_BOOT = "import sys; from slidepull.cli import main; sys.exit(main())"


def run_cli(*args, timeout=300, cwd=None):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    cmd = [sys.executable, "-c", CLI_BOOT, *[str(a) for a in args]]
    return subprocess.run(cmd, cwd=cwd or ROOT, capture_output=True, text=True, timeout=timeout, env=env)


# --------------------------------------------------------------------------- API

def make_app(data_dir, workers=1):
    """SPEC/brief: slidepull.api.app.create_app(data_dir=..., workers=...); fallback: env + `app`."""
    import importlib
    import slidepull.api.app as appmod
    if hasattr(appmod, "create_app"):
        return appmod.create_app(data_dir=Path(data_dir), workers=workers)
    os.environ["SLIDEPULL_DATA_DIR"] = str(data_dir)
    os.environ["SLIDEPULL_WORKERS"] = str(workers)
    appmod = importlib.reload(appmod)
    return appmod.app


def wait_job(client, job_id, timeout=240, statuses=("done", "failed")):
    t0 = time.time()
    last = None
    while time.time() - t0 < timeout:
        r = client.get(f"/api/jobs/{job_id}")
        assert r.status_code == 200, f"GET /api/jobs/{job_id} -> {r.status_code} {r.text[:300]}"
        last = r.json()
        if last.get("status") in statuses:
            return last
        time.sleep(0.2)
    raise AssertionError(f"job {job_id} did not reach {statuses} within {timeout}s; last={last}")


def jobs_list(payload):
    """GET /api/jobs may return a bare list or {"jobs": [...]}; accept both."""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for v in payload.values():
            if isinstance(v, list):
                return v
    raise AssertionError(f"unexpected /api/jobs payload: {str(payload)[:300]}")
