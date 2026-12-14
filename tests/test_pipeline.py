"""core/pipeline.py — SPEC 'core/pipeline.py'."""
from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from helpers import duration_of, png_size

STAGES = ["probe", "convert", "detect", "export"]
WEIGHT_START = {"probe": 0.0, "convert": 0.05, "detect": 0.60, "export": 0.90}


@pytest.fixture(scope="module")
def pipeline():
    from slidepull.core import pipeline
    return pipeline


@pytest.fixture(scope="module")
def full_run(pipeline, server, tmp_path_factory):
    out = tmp_path_factory.mktemp("pipe")
    events = []
    result = pipeline.run(server.url("/media/index.m3u8"), out, on_event=events.append)
    return dict(out=out, events=events, result=result)


def test_run_writes_video_slides_and_zip(full_run):
    out, res = full_run["out"], full_run["result"]
    video = out / "video.mp4"
    assert video.is_file()
    assert Path(res["video"]).resolve() == video.resolve()
    assert duration_of(video) == pytest.approx(48.0, abs=1.0)
    assert Path(res["zip"]).resolve() == (out / "slides.zip").resolve() and (out / "slides.zip").is_file()
    sdir = out / "slides"
    assert sdir.is_dir()
    pngs = sorted(sdir.rglob("slide_*.png"))
    assert len(pngs) == len(res["slides"]) >= 1
    assert all(png_size(p) == (1280, 720) for p in pngs)


def test_run_returns_manifest(full_run):
    res = full_run["result"]
    for key in ("source", "video_duration", "slides", "video", "zip"):
        assert key in res, f"pipeline.run result missing {key!r}"
    assert res["video_duration"] == pytest.approx(48.0, abs=1.0)
    for i, s in enumerate(res["slides"]):
        assert s["index"] == i + 1
        for key in ("start", "end", "capture_time", "file", "needs_check", "manual", "score"):
            assert key in s, f"slide {i + 1} missing {key!r}"


def test_zip_contains_all_pngs_pdf_and_json(full_run):
    res = full_run["result"]
    with zipfile.ZipFile(res["zip"]) as z:
        names = [Path(n).name for n in z.namelist()]
        assert "slides.pdf" in names and "slides.json" in names
        pngs = sorted(n for n in names if n.startswith("slide_") and n.endswith(".png"))
        assert pngs == [f"slide_{i:03d}.png" for i in range(1, len(res["slides"]) + 1)]
        jname = next(n for n in z.namelist() if n.endswith("slides.json"))
        manifest = json.loads(z.read(jname))
        assert len(manifest["slides"]) == len(res["slides"])
        assert z.testzip() is None


def test_events_have_shape_and_stage_order(full_run):
    ev = full_run["events"]
    assert ev, "on_event never called"
    for e in ev:
        assert set(("stage", "progress", "message")) <= set(e), e
        assert e["stage"] in STAGES, e
        assert 0.0 <= float(e["progress"]) <= 1.0, e
        assert isinstance(e["message"], str)
    order = [STAGES.index(e["stage"]) for e in ev]
    assert order == sorted(order), f"stages went backwards: {[e['stage'] for e in ev]}"
    firsts = []
    for e in ev:
        if e["stage"] not in firsts:
            firsts.append(e["stage"])
    assert firsts == STAGES, f"stages seen: {firsts}"


def test_event_progress_is_overall_weighted(full_run):
    """'Overall progress weights: probe 5%, convert 55%, detect 30%, export 10%' -> progress is overall."""
    ev = full_run["events"]
    prog = [float(e["progress"]) for e in ev]
    assert all(b >= a - 1e-9 for a, b in zip(prog, prog[1:])), f"overall progress went backwards: {prog}"
    for e in ev:
        lo = WEIGHT_START[e["stage"]]
        assert float(e["progress"]) >= lo - 0.01, f"{e['stage']} event at {e['progress']} < stage start {lo}"
    assert prog[-1] == pytest.approx(1.0)


def test_skip_slides(pipeline, server, tmp_path):
    events = []
    res = pipeline.run(server.url("/media/index.m3u8"), tmp_path, on_event=events.append, skip_slides=True)
    assert (tmp_path / "video.mp4").is_file()
    assert Path(res["video"]).resolve() == (tmp_path / "video.mp4").resolve()
    stages = {e["stage"] for e in events}
    assert "detect" not in stages and "export" not in stages
    assert not list(tmp_path.rglob("slide_*.png"))


def test_run_on_uploaded_mp4(pipeline, videos, tmp_path):
    res = pipeline.run(videos["builds"]["path"], tmp_path)
    assert (tmp_path / "video.mp4").is_file()
    assert len(res["slides"]) >= 1
    assert all(png_size(p) == (960, 540) for p in (tmp_path / "slides").rglob("slide_*.png"))


def test_run_with_crop_exports_cropped_images(pipeline, videos, tmp_path):
    from slidepull.core.slides import SlideOptions
    res = pipeline.run(videos["clean"]["path"], tmp_path, slide_options=SlideOptions(crop=(0.0, 0.0, 0.5, 0.5)))
    pngs = sorted((tmp_path / "slides").rglob("slide_*.png"))
    assert pngs and len(pngs) == len(res["slides"])
    for p in pngs:
        w, h = png_size(p)
        assert abs(w - 640) <= 2 and abs(h - 360) <= 2, f"{p.name} is {w}x{h}; crop (0,0,.5,.5) of 1280x720"


def test_run_headers_reach_converter(pipeline, server, tmp_path):
    res = pipeline.run(server.url("/cookie/media/index.m3u8"), tmp_path, headers={"Cookie": "session=abc123"},
                       skip_slides=True)
    assert Path(res["video"]).is_file()


def test_run_drm_raises_typed_error(pipeline, server, tmp_path):
    from slidepull.core.errors import DRMProtectedError
    events = []
    before = len(server.requests("/drm/", ".ts"))
    with pytest.raises(DRMProtectedError):
        pipeline.run(server.url("/drm/sample_aes.m3u8"), tmp_path, on_event=events.append)
    assert len(server.requests("/drm/", ".ts")) == before, "segments fetched for a DRM stream"
    assert not any(e.get("stage") in ("detect", "export") for e in events)
