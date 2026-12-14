"""core/export.py — SPEC 'core/export.py' (+ Addendum 1 needs_check/manual/score in slides.json).

Slides are built by hand from ground truth so these tests do not depend on detector quality.
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from helpers import frame_distance, load_gray, pdf_page_count, png_size


@pytest.fixture(scope="module")
def mods():
    from slidepull.core import export, slides
    return export, slides


def _gt_slides(slides_mod, v, offset=3.0):
    starts = v["slides"]
    out = []
    for i, st in enumerate(starts):
        end = starts[i + 1] if i + 1 < len(starts) else v["duration"]
        out.append(slides_mod.Slide(index=i + 1, start=st, end=end, capture_time=st + offset, score=0.5,
                                    needs_check=(i == 2), manual=(i == 4)))
    return out


@pytest.fixture(scope="module")
def exported(mods, videos, tmp_path_factory):
    export, slides_mod = mods
    v = videos["clean"]
    out = tmp_path_factory.mktemp("export")
    sl = _gt_slides(slides_mod, v)
    res = export.export_slides(v["path"], sl, out)
    return dict(res=res, out=out, slides=sl, v=v)


def test_png_per_slide_named_in_order(exported):
    res, out = exported["res"], exported["out"]
    imgs = [Path(p) for p in res.images]
    assert len(imgs) == len(exported["slides"]) == 6
    assert [p.name for p in imgs] == [f"slide_{i:03d}.png" for i in range(1, 7)]
    for p in imgs:
        assert p.is_file(), p
        assert p.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"
    assert len(list(out.rglob("slide_*.png"))) == 6


def test_png_full_resolution(exported):
    for p in exported["res"].images:
        assert png_size(p) == (1280, 720), f"{p} is {png_size(p)}, expected full-res 1280x720"


def test_png_is_frame_at_capture_time(exported):
    v = exported["v"]
    gts = [load_gray(p) for p in v["slide_images"]]
    for i, p in enumerate(exported["res"].images):
        img = load_gray(p)
        dists = [frame_distance(img, g) for g in gts]
        assert int(np.argmin(dists)) == i and dists[i] < 0.03, \
            f"{Path(p).name} does not show slide {i + 1} (distances {np.round(dists, 3).tolist()})"


def test_pdf_one_page_per_slide_in_order(exported):
    res = exported["res"]
    assert res.pdf is not None and Path(res.pdf).name == "slides.pdf" and Path(res.pdf).is_file()
    assert Path(res.pdf).read_bytes()[:5] == b"%PDF-"
    assert pdf_page_count(res.pdf) == 6
    import pypdf
    reader = pypdf.PdfReader(str(res.pdf))
    pngs = [load_gray(p) for p in res.images]
    for k, page in enumerate(reader.pages):
        w, h = float(page.mediabox.width), float(page.mediabox.height)
        assert w / h == pytest.approx(1280 / 720, rel=0.01), f"page {k + 1} is {w}x{h}, not the image aspect"
        imgs = page.images
        assert len(imgs) >= 1, f"page {k + 1} has no image"
        pil = imgs[0].image.convert("L").resize((320, 180))
        d = [frame_distance(np.asarray(pil), p) for p in pngs]
        assert int(np.argmin(d)) == k, f"PDF page {k + 1} shows slide {int(np.argmin(d)) + 1}"


def test_manifest_schema(exported):
    res, sl, v = exported["res"], exported["slides"], exported["v"]
    assert res.manifest is not None and Path(res.manifest).name == "slides.json"
    m = json.loads(Path(res.manifest).read_text())
    for key in ("source", "video_duration", "slides"):
        assert key in m, f"manifest missing {key!r}"
    assert m["video_duration"] == pytest.approx(v["duration"], abs=1.0)
    assert len(m["slides"]) == 6
    base = Path(res.manifest).parent
    for i, (row, s) in enumerate(zip(m["slides"], sl)):
        for key in ("index", "start", "end", "capture_time", "file", "needs_check", "manual", "score"):
            assert key in row, f"slides[{i}] missing {key!r}: {row}"
        assert row["index"] == i + 1
        for key in ("start", "end", "capture_time"):
            assert row[key] == pytest.approx(getattr(s, key), abs=0.006)
            assert round(row[key], 2) == row[key], f"{key}={row[key]} not rounded to 0.01 s"
        f = Path(row["file"])
        assert f.name == f"slide_{i + 1:03d}.png"
        assert (f if f.is_absolute() else base / f).is_file() or (base / f.name).is_file()
        assert row["needs_check"] == s.needs_check and row["manual"] == s.manual


def test_formats_png_only(mods, videos, tmp_path):
    export, slides_mod = mods
    v = videos["clean"]
    res = export.export_slides(v["path"], _gt_slides(slides_mod, v)[:2], tmp_path, formats=("png",))
    assert len(res.images) == 2
    assert res.pdf is None and res.manifest is None
    assert not list(tmp_path.rglob("slides.pdf")) and not list(tmp_path.rglob("slides.json"))


def test_export_960_fixture_full_res(mods, videos, tmp_path):
    export, slides_mod = mods
    v = videos["fades"]
    res = export.export_slides(v["path"], _gt_slides(slides_mod, v), tmp_path)
    assert len(res.images) == 6 and pdf_page_count(res.pdf) == 6
    assert all(png_size(p) == (960, 540) for p in res.images)
