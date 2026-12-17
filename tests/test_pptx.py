"""Addendum 9: PowerPoint export next to the PDF (core, pipeline, API, CLI)."""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from pptx import Presentation

from helpers import make_app, run_cli, wait_job


def _deck(path):
    prs = Presentation(str(path))
    return prs, list(prs.slides)


@pytest.fixture(scope="module")
def clean_slides(videos):
    from slidepull.core.slides import detect_slides
    return detect_slides(videos["clean"]["path"])


def test_normalize_formats():
    from slidepull.core.errors import InvalidInputError
    from slidepull.core.export import normalize_formats as n
    assert n(None) == ["pdf"] and n([]) == ["pdf"] and n("pdf") == ["pdf"]
    assert n("pptx") == ["pptx"] and n("PowerPoint") == ["pptx"] and n(".ppt") == ["pptx"]
    assert n("both") == ["pdf", "pptx"] and n(["pptx", "pdf", "pdf"]) == ["pdf", "pptx"]
    for bad in ("doc", ["pdf", "key"], 5, [True], {"a": 1}):
        with pytest.raises(InvalidInputError):
            n(bad)


def test_export_pptx_one_full_bleed_picture_per_slide(videos, clean_slides, tmp_path):
    from slidepull.core.export import export_slides
    res = export_slides(videos["clean"]["path"], clean_slides, tmp_path, ("png", "pptx", "json"),
                        title="Q3 Growth Webinar", source="https://x.example/q3/master.m3u8")
    assert res.pptx == tmp_path / "slides.pptx" and res.pdf is None
    prs, slides = _deck(res.pptx)
    assert len(slides) == len(clean_slides)
    assert abs(prs.slide_height / prs.slide_width - 9 / 16) < 0.002, "16:9 video -> 16:9 page"
    for s, sl in zip(clean_slides, slides):
        pics = [sh for sh in sl.shapes if sh.shape_type == 13]  # PICTURE
        assert len(pics) == 1 and len(sl.shapes) == 1, "just the picture, no decoration"
        p = pics[0]
        assert (p.left, p.top, p.width, p.height) == (0, 0, prs.slide_width, prs.slide_height)
        notes = sl.notes_slide.notes_text_frame.text
        mm, ss = divmod(int(round(s.start)), 60)
        assert notes.startswith(f"Slide {s.index} · {mm:02d}:{ss:02d}") and "Q3 Growth Webinar" in notes
    assert prs.core_properties.title == "Q3 Growth Webinar" and prs.core_properties.author == "SlidePull"
    # the picture is the exported PNG itself
    blob = slides[2].shapes[0].image.blob
    assert blob == (tmp_path / "slide_003.png").read_bytes()


def test_export_pptx_matches_other_aspect_ratios(videos, clean_slides, tmp_path):
    from slidepull.core.export import export_slides
    crop = (0.0, 0.0, 0.5, 1.0)  # 640x720 pictures
    res = export_slides(videos["clean"]["path"], clean_slides[:2], tmp_path, ("png", "pptx"), crop=crop)
    prs, _ = _deck(res.pptx)
    assert abs(prs.slide_height / prs.slide_width - 720 / 640) < 0.002


def test_huge_pictures_go_in_as_jpeg(videos, clean_slides, tmp_path, monkeypatch):
    from slidepull.core import export
    monkeypatch.setattr(export, "JPEG_OVER_BYTES", 0)
    res = export.export_slides(videos["clean"]["path"], clean_slides[:2], tmp_path, ("png", "pptx"))
    _, slides = _deck(res.pptx)
    assert all(sl.shapes[0].image.content_type == "image/jpeg" for sl in slides)
    assert not (tmp_path / ".pptx-tmp").exists()


def test_pipeline_formats_and_on_demand(videos, tmp_path):
    from slidepull.core import pipeline
    res = pipeline.run(videos["clean"]["path"], tmp_path, export_formats="pptx", title="Deck")
    sd = tmp_path / "slides"
    assert (sd / "slides.pptx").exists() and not (sd / "slides.pdf").exists()
    assert res["pptx"] and res["pdf"] is None
    names = zipfile.ZipFile(tmp_path / "slides.zip").namelist()
    assert "slides.pptx" in names and "slides.pdf" not in names
    m = json.loads((sd / "slides.json").read_text())
    assert m["export_formats"] == ["pptx"] and m["title"] == "Deck"
    # the other format on demand, also added to the ZIP
    pdf = pipeline.ensure_export(tmp_path, "pdf")
    assert pdf.exists() and "slides.pdf" in zipfile.ZipFile(tmp_path / "slides.zip").namelist()
    # edits re-export the chosen format
    n = len(m["slides"])
    pipeline.edit_slides(tmp_path, remove=[1])
    _, slides = _deck(sd / "slides.pptx")
    assert len(slides) == n - 1
    # re-detect keeps the format choice
    pipeline.redetect(tmp_path)
    assert (sd / "slides.pptx").exists()


# --------------------------------------------------------------------------- API

@pytest.fixture(scope="module")
def client(tmp_path_factory):
    from fastapi.testclient import TestClient
    with TestClient(make_app(tmp_path_factory.mktemp("pptx") / "data", workers=1)) as c:
        yield c


def _upload(client, videos, **form):
    with open(videos["clean"]["path"], "rb") as f:
        r = client.post("/api/jobs", files={"file": ("Q3 webinar.mp4", f, "video/mp4")}, data=form)
    assert r.status_code == 202, r.text
    st = wait_job(client, r.json()["id"])
    assert st["status"] == "done", st
    return st


@pytest.mark.parametrize("value", [["doc"], "keynote", 5, [True], ["pdf", 3]])
def test_api_rejects_bad_formats(client, server, value):
    r = client.post("/api/jobs", json={"url": server.url("/media/index.m3u8"), "export_formats": value})
    assert r.status_code == 400 and "pptx" in r.json()["error"]


def test_api_pptx_job(client, videos):
    st = _upload(client, videos, export_formats='["pptx"]')
    res = st["result"]
    assert st["export_formats"] == ["pptx"] and res["export_formats"] == ["pptx"]
    r = client.get(res["pptx_url"])
    assert r.status_code == 200 and r.content[:4] == b"PK\x03\x04"
    prs = Presentation(io.BytesIO(r.content))
    assert len(prs.slides) == res["slide_count"]
    assert prs.core_properties.title == "Q3 webinar"
    names = zipfile.ZipFile(io.BytesIO(client.get(res["zip_url"]).content)).namelist()
    assert "slides.pptx" in names
    # the PDF still works (made on first download)
    r = client.get(res["pdf_url"])
    assert r.status_code == 200 and r.content[:4] == b"%PDF"


def test_api_pdf_job_gets_pptx_on_demand_and_after_edits(client, videos):
    st = _upload(client, videos)  # default: PDF only
    res = st["result"]
    assert st["export_formats"] == ["pdf"] and res["pptx_url"]
    names = zipfile.ZipFile(io.BytesIO(client.get(res["zip_url"]).content)).namelist()
    assert "slides.pptx" not in names
    r = client.get(res["pptx_url"])
    assert r.status_code == 200 and len(Presentation(io.BytesIO(r.content)).slides) == res["slide_count"]
    names = zipfile.ZipFile(io.BytesIO(client.get(res["zip_url"]).content)).namelist()
    assert "slides.pptx" in names, "a deck made on demand is added to the ZIP"
    # edits: the stale deck is dropped and made again with the new slide list
    r = client.post(f"/api/jobs/{st['id']}/slides", json={"remove": [1]})
    assert r.status_code == 200
    r = client.get(r.json()["result"]["pptx_url"])
    assert len(Presentation(io.BytesIO(r.content)).slides) == res["slide_count"] - 1
    # rename: the deck's title follows
    client.patch(f"/api/jobs/{st['id']}", json={"title": "Board deck"})
    prs = Presentation(io.BytesIO(client.get(res["pptx_url"]).content))
    assert prs.core_properties.title == "Board deck"


def test_api_redetect_can_change_formats(client, videos):
    st = _upload(client, videos)
    r = client.post(f"/api/jobs/{st['id']}/redetect", json={"export_formats": "both"})
    assert r.status_code == 202
    st2 = wait_job(client, st["id"])
    assert st2["export_formats"] == ["pdf", "pptx"]
    names = zipfile.ZipFile(io.BytesIO(client.get(st2["result"]["zip_url"]).content)).namelist()
    assert {"slides.pdf", "slides.pptx"} <= set(names)
    assert client.post(f"/api/jobs/{st['id']}/redetect", json={"export_formats": "doc"}).status_code == 400


def test_old_job_without_pptx_still_works(client, videos):
    """A job from before PowerPoint export: no export_formats anywhere, no slides.pptx."""
    st = _upload(client, videos)
    job = client.app.state.store.get(st["id"])
    m = json.loads((job.dir / "slides" / "slides.json").read_text())
    m.pop("export_formats", None)
    m.pop("title", None)
    (job.dir / "slides" / "slides.json").write_text(json.dumps(m))
    r = client.get(st["result"]["pptx_url"])
    assert r.status_code == 200 and r.content[:2] == b"PK"


# --------------------------------------------------------------------------- CLI

@pytest.mark.parametrize("fmt,files", [("pptx", {"slides.pptx"}), ("both", {"slides.pptx", "slides.pdf"}),
                                       ("pdf", {"slides.pdf"})])
def test_cli_format(videos, tmp_path, fmt, files):
    out = tmp_path / "o"
    r = run_cli("slides", videos["clean"]["path"], "-o", out, "--format", fmt, "-q")
    assert r.returncode == 0, r.stderr
    got = {p.name for p in out.glob("slides.p*")}
    assert got == files
    if "slides.pptx" in files:
        assert "PowerPoint:" in r.stdout


def test_desktop_save_pptx_made_on_demand(tmp_path, videos, monkeypatch):
    import sys
    import types

    from slidepull import desktop
    from slidepull.api.jobs import Job, JobStore
    from slidepull.core import pipeline
    monkeypatch.setitem(sys.modules, "webview", types.SimpleNamespace(SAVE_DIALOG=30))
    store = JobStore(tmp_path / "data", 1)
    jid, jdir = store.new_job_dir()
    pipeline.run(videos["clean"]["path"], jdir)
    store.add(Job(jid, jdir, title="Demo", status="done"))
    dest = tmp_path / "Demo-slides.pptx"

    class W:
        def create_file_dialog(self, *a, **k):
            return str(dest)

    res = desktop.DesktopApi(store, [W()]).save_file(jid, "pptx", "Demo-slides.pptx")
    assert res["ok"] and dest.read_bytes()[:2] == b"PK"
    store.shutdown()
