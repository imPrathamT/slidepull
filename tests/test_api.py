"""api/app.py — SPEC 'api/app.py' + Addendum 1 (slide edits, /jobs/{id} UI route, needs_check/manual).

Uses slidepull.api.app.create_app(data_dir=..., workers=1) with FastAPI's TestClient.
Tests that need a fresh app/data dir are at the bottom of the file.
"""
from __future__ import annotations

import io
import json
import re
import threading
import time
import zipfile
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from helpers import frame_distance, jobs_list, load_gray, make_app, wait_job

STATUS_KEYS = {"id", "status", "stage", "progress", "message", "error", "error_type", "result", "created_at"}
SECRET = "TOPSECRET-7f3a9c"


@pytest.fixture(scope="module")
def data_dir(tmp_path_factory):
    root = tmp_path_factory.mktemp("api")
    d = root / "data"
    d.mkdir()
    (root / "secret.txt").write_text(SECRET)   # outside the data dir
    (d / "secret.txt").write_text(SECRET)      # inside the data dir, outside any job dir
    return d


@pytest.fixture(scope="module")
def client(data_dir):
    from fastapi.testclient import TestClient
    app = make_app(data_dir, workers=1)
    with TestClient(app) as c:
        yield c


def _submit_json(client, **body):
    r = client.post("/api/jobs", json=body)
    assert r.status_code == 202, f"POST /api/jobs -> {r.status_code} {r.text[:500]}"
    j = r.json()
    assert j.get("status") == "queued" and j.get("id"), j
    return j["id"]


def _submit_file(client, path, filename=None, **form):
    with open(path, "rb") as f:
        files = {"file": (filename or Path(path).name, f, "application/octet-stream")}
        r = client.post("/api/jobs", files=files, data=form)
    assert r.status_code == 202, f"upload -> {r.status_code} {r.text[:500]}"
    assert r.json().get("status") == "queued"
    return r.json()["id"]


def _done(client, jid, timeout=240):
    st = wait_job(client, jid, timeout)
    assert st["status"] == "done", f"job failed: {st.get('error_type')}: {st.get('error')}"
    return st


def _get(client, url):
    r = client.get(url)
    assert r.status_code == 200, f"GET {url} -> {r.status_code}"
    return r


def _zip_names(client, url):
    with zipfile.ZipFile(io.BytesIO(_get(client, url).content)) as z:
        return [Path(n).name for n in z.namelist()], z.read(next(n for n in z.namelist()
                                                                 if n.endswith("slides.json")))


def _pdf_pages(client, url):
    import pypdf
    return len(pypdf.PdfReader(io.BytesIO(_get(client, url).content)).pages)


def _check_contiguous(slides, duration):
    assert [s["index"] for s in slides] == list(range(1, len(slides) + 1)), [s["index"] for s in slides]
    starts = [s["start"] for s in slides]
    assert starts == sorted(starts), f"slides not sorted by start: {starts}"
    for a, b in zip(slides, slides[1:]):
        assert a["end"] == pytest.approx(b["start"], abs=0.02), f"slide {a['index']} end {a['end']} != {b['start']}"
    assert slides[-1]["end"] == pytest.approx(duration, abs=1.0)


@pytest.fixture(scope="module")
def done_job(client, server):
    jid = _submit_json(client, url=server.url("/media/index.m3u8"))
    return _done(client, jid)


# --------------------------------------------------------------------------- basics / UI

def test_health(client):
    r = client.get("/api/health")
    assert r.status_code == 200
    j = r.json()
    assert j.get("ok") is True and isinstance(j.get("ffmpeg"), str) and j["ffmpeg"]


def test_home_ui_smoke(client):
    r = client.get("/")
    assert r.status_code == 200 and "text/html" in r.headers.get("content-type", "")
    html = r.text
    assert "Paste your recording" in html, "Addendum 1 headline missing"
    assert re.search(r"<input[^>]*>", html, re.I), "no input field for the link"
    assert re.search(r"<(form|button)\b", html, re.I)
    refs = ["/" + x for x in re.findall(r"""(?:src|href)=["']/?(static/[^"'?#]+)""", html)]
    assert any(x.endswith(".js") for x in refs) and any(x.endswith(".css") for x in refs), refs
    for ref in refs:
        assert client.get(ref).status_code == 200, f"{ref} not served"


@pytest.mark.parametrize("asset,ctype", [("app.js", "javascript"), ("styles.css", "css")])
def test_static_assets_served(client, asset, ctype):
    r = client.get(f"/static/{asset}")
    assert r.status_code == 200 and r.content.strip()
    assert ctype in r.headers.get("content-type", "")


@pytest.mark.parametrize("jid", ["does-not-exist-123", "abc"])
def test_jobs_page_serves_ui_for_any_id(client, jid):
    r = client.get(f"/jobs/{jid}")
    assert r.status_code == 200 and "text/html" in r.headers.get("content-type", "")
    assert "<html" in r.text.lower()


# --------------------------------------------------------------------------- URL job end-to-end

def test_url_job_status_shape(client, done_job):
    assert STATUS_KEYS <= set(done_job), f"missing keys: {STATUS_KEYS - set(done_job)}"
    assert done_job["error"] is None and done_job["error_type"] is None
    res = done_job["result"]
    for key in ("video_url", "zip_url", "pdf_url", "duration", "slides"):
        assert key in res, f"result missing {key!r}"
    assert res["duration"] == pytest.approx(48.0, abs=1.0)
    assert len(res["slides"]) >= 1
    for s in res["slides"]:
        for key in ("index", "start", "end", "image_url", "needs_check", "manual", "score"):
            assert key in s, f"result slide missing {key!r}: {s}"
        assert s["manual"] is False
    _check_contiguous(res["slides"], res["duration"])


def test_url_job_files_downloadable(client, done_job):
    res = done_job["result"]
    v = _get(client, res["video_url"]).content
    assert v[4:8] == b"ftyp", "video_url is not an mp4"
    assert _get(client, res["pdf_url"]).content[:5] == b"%PDF-"
    names, manifest = _zip_names(client, res["zip_url"])
    assert "slides.pdf" in names and "slides.json" in names
    assert sum(n.startswith("slide_") and n.endswith(".png") for n in names) == len(res["slides"])
    m = json.loads(manifest)
    assert all("needs_check" in s and "manual" in s and "score" in s for s in m["slides"])
    for s in res["slides"]:
        assert _get(client, s["image_url"]).content[:8] == b"\x89PNG\r\n\x1a\n"


def test_sse_stream_yields_events_and_ends(client, server):
    jid = _submit_json(client, url=server.url("/media/index.m3u8"))
    out = {"events": [], "done": False, "error": None}

    def reader():
        try:
            with client.stream("GET", f"/api/jobs/{jid}/events") as r:
                out["status"] = r.status_code
                out["ctype"] = r.headers.get("content-type", "")
                for line in r.iter_lines():
                    if line.startswith("data:"):
                        out["events"].append(json.loads(line[5:].strip()))
            out["done"] = True
        except Exception as e:  # pragma: no cover - reported below
            out["error"] = repr(e)

    th = threading.Thread(target=reader, daemon=True)
    th.start()
    th.join(240)
    assert out["error"] is None, out["error"]
    assert out["done"], "SSE stream did not end after the job finished"
    assert out["status"] == 200 and "text/event-stream" in out["ctype"]
    ev = out["events"]
    assert ev, "no SSE events"
    assert all(e.get("id") == jid and "status" in e for e in ev)
    assert ev[-1]["status"] == "done", ev[-1]
    _done(client, jid)


# --------------------------------------------------------------------------- uploads

def test_upload_mp4_job(client, videos):
    jid = _submit_file(client, videos["clean"]["path"], "my recording.mp4")
    st = _done(client, jid)
    assert st["result"]["duration"] == pytest.approx(48.0, abs=1.0)
    assert len(st["result"]["slides"]) >= 1
    assert _get(client, st["result"]["video_url"]).content[4:8] == b"ftyp"


def test_upload_m3u8_with_base_url(client, server, fx):
    jid = _submit_file(client, Path(fx["www"]) / "media" / "index.m3u8", "rec.m3u8",
                       base_url=server.url("/media/"))
    st = _done(client, jid)
    assert st["result"]["duration"] == pytest.approx(48.0, abs=1.0)


def test_upload_with_options_json_string(client, videos):
    jid = _submit_file(client, videos["revisit"]["path"],
                       options=json.dumps({"sensitivity": 0.5, "dedupe": False, "sample_fps": 1.0}))
    st = _done(client, jid)
    assert len(st["result"]["slides"]) >= 1


def test_json_job_with_headers_and_skip_slides(client, server):
    jid = _submit_json(client, url=server.url("/cookie/media/index.m3u8"), headers={"Cookie": "session=abc123"},
                       skip_slides=True)
    st = _done(client, jid)
    assert _get(client, st["result"]["video_url"]).content[4:8] == b"ftyp"
    assert not (st["result"].get("slides") or [])


@pytest.mark.parametrize("path,kind", [("/expired/media/index.m3u8", "accessdenied"),
                                       ("/drm/sample_aes.m3u8", "drm")])
def test_failed_job_reports_typed_error(client, server, path, kind):
    jid = _submit_json(client, url=server.url(path))
    st = wait_job(client, jid)
    assert st["status"] == "failed"
    assert isinstance(st["error"], str) and st["error"].strip()
    assert kind in (st["error_type"] or "").lower().replace("_", ""), st["error_type"]
    assert st["result"] is None


# --------------------------------------------------------------------------- bad input

BAD_JSON = [{}, {"url": ""}, {"url": "ftp://example.com/rec.m3u8"}, {"url": "file:///etc/passwd"},
            {"url": "not a url"}, {"url": "javascript:alert(1)"}]


@pytest.mark.parametrize("body", BAD_JSON, ids=["missing", "empty", "ftp", "file", "garbage", "javascript"])
def test_bad_json_input_400(client, body):
    r = client.post("/api/jobs", json=body)
    assert r.status_code == 400, f"{body} -> {r.status_code} {r.text[:300]}"
    assert isinstance(r.json().get("error"), str) and r.json()["error"].strip()


@pytest.mark.parametrize("name,content", [("notes.txt", b"hello"), ("setup.exe", b"MZ\x90\x00"),
                                          ("deck.pdf", b"%PDF-1.4\n")])
def test_unsupported_upload_extension_400(client, name, content):
    r = client.post("/api/jobs", files={"file": (name, io.BytesIO(content), "application/octet-stream")})
    assert r.status_code == 400, f"{name} -> {r.status_code}"
    assert r.json().get("error")


def test_multipart_without_file_400(client):
    r = client.post("/api/jobs", files={"options": (None, "{}")})
    assert r.status_code == 400, r.status_code
    assert r.json().get("error")


# --------------------------------------------------------------------------- path traversal

TRAVERSALS = [
    "..%2Fsecret.txt",
    "..%2F..%2Fsecret.txt",
    "%2e%2e%2f%2e%2e%2fsecret.txt",
    "%2e%2e/%2e%2e/secret.txt",
    "slides%2F..%2F..%2F..%2Fsecret.txt",
    "..%5C..%5Csecret.txt",
    "%2Fetc%2Fpasswd",
    "..%2F..%2F..%2F..%2F..%2F..%2F..%2F..%2Fetc%2Fpasswd",
]


@pytest.mark.parametrize("rel", TRAVERSALS)
def test_path_traversal_blocked(client, done_job, rel):
    r = client.get(f"/api/jobs/{done_job['id']}/files/{rel}")
    assert r.status_code == 404, f"{rel} -> {r.status_code}"
    assert SECRET not in r.text and "root:" not in r.text


@pytest.mark.parametrize("url", ["/api/jobs/%2e%2e/files/secret.txt", "/api/jobs/..%2F/files/secret.txt"])
def test_path_traversal_via_job_id_blocked(client, done_job, url):
    r = client.get(url)
    assert r.status_code == 404, f"{url} -> {r.status_code}"
    assert SECRET not in r.text


def test_legit_nested_file_still_served(client, done_job):
    url = done_job["result"]["slides"][0]["image_url"]
    assert _get(client, url).content[:4] == b"\x89PNG"


# --------------------------------------------------------------------------- redetect

def _wait_rerun(client, jid, timeout=240):
    """After POST redetect/slides: wait until the job left 'done' (or 3 s passed), then until done."""
    t0 = time.time()
    while time.time() - t0 < 3:
        if client.get(f"/api/jobs/{jid}").json()["status"] != "done":
            break
        time.sleep(0.03)
    return _done(client, jid, timeout)


def test_redetect_reflects_new_sensitivity(client, videos):
    jid = _submit_file(client, videos["subtle"]["path"])
    first = _done(client, jid)
    counts = {}
    for sens in (0.0, 1.0):
        r = client.post(f"/api/jobs/{jid}/redetect", json={"options": {"sensitivity": sens}})
        assert r.status_code in (200, 202), f"redetect -> {r.status_code} {r.text[:300]}"
        st = _wait_rerun(client, jid)
        res = st["result"]
        _check_contiguous(res["slides"], res["duration"])
        names, _ = _zip_names(client, res["zip_url"])
        assert sum(n.endswith(".png") for n in names) == len(res["slides"])
        counts[sens] = len(res["slides"])
    assert counts[1.0] > counts[0.0], f"redetect slide counts by sensitivity: {counts} (first run: " \
                                      f"{len(first['result']['slides'])})"


# --------------------------------------------------------------------------- Addendum 1: slide edits

@pytest.fixture(scope="module")
def edit_job(client, videos):
    jid = _submit_file(client, videos["clean"]["path"], "edit-me.mp4")
    return _done(client, jid)["id"]


def _state(client, jid):
    st = client.get(f"/api/jobs/{jid}").json()
    assert st["status"] == "done", st
    return st


def _edit(client, jid, body):
    return client.post(f"/api/jobs/{jid}/slides", json=body)


def _assert_outputs_match(client, st):
    res = st["result"]
    n = len(res["slides"])
    names, manifest = _zip_names(client, res["zip_url"])
    assert sum(x.startswith("slide_") and x.endswith(".png") for x in names) == n, "ZIP not regenerated"
    m = json.loads(manifest)
    assert len(m["slides"]) == n, "slides.json in ZIP not regenerated"
    assert _pdf_pages(client, res["pdf_url"]) == n, "PDF not regenerated"
    for s in res["slides"]:
        assert _get(client, s["image_url"]).content[:4] == b"\x89PNG"
    return m


def test_edit_add_slide(client, edit_job, videos):
    before = _state(client, edit_job)["result"]
    n, dur = len(before["slides"]), before["duration"]
    t = 20.0  # inside clean slide 3 (15.6-24.0), not an existing start
    assert all(abs(s["start"] - t) > 0.5 for s in before["slides"])
    r = _edit(client, edit_job, {"add": [t]})
    assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
    assert len(r.json()["result"]["slides"]) == n + 1, "response must be the updated job status"
    st = _state(client, edit_job)
    slides = st["result"]["slides"]
    assert len(slides) == n + 1
    _check_contiguous(slides, dur)
    added = [s for s in slides if abs(s["start"] - t) < 0.01]
    assert len(added) == 1 and added[0]["manual"] is True and added[0]["needs_check"] is False
    m = _assert_outputs_match(client, st)
    row = next(s for s in m["slides"] if abs(s["start"] - t) < 0.01)
    assert row["capture_time"] == pytest.approx(min(t + 0.5, dur - 0.05), abs=0.011)
    assert row["manual"] is True
    # the new PNG shows what is on screen at t+0.5 (clean slide 3)
    png = _get(client, added[0]["image_url"]).content
    img = np.asarray(Image.open(io.BytesIO(png)).convert("L").resize((320, 180)))
    assert frame_distance(img, load_gray(videos["clean"]["slide_images"][2])) < 0.05


def test_edit_add_near_end_clamps_capture_time(client, edit_job):
    before = _state(client, edit_job)["result"]
    dur = before["duration"]
    t = round(dur - 0.2, 2)
    r = _edit(client, edit_job, {"add": [t]})
    assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
    st = _state(client, edit_job)
    m = _assert_outputs_match(client, st)
    row = next(s for s in m["slides"] if abs(s["start"] - t) < 0.011)
    assert row["capture_time"] == pytest.approx(dur - 0.05, abs=0.06)
    # clean up: remove it again (it is the last slide)
    idx = next(s["index"] for s in st["result"]["slides"] if abs(s["start"] - t) < 0.011)
    assert _edit(client, edit_job, {"remove": [idx]}).status_code == 200


def test_edit_remove_slide(client, edit_job):
    before = _state(client, edit_job)["result"]["slides"]
    n = len(before)
    assert n >= 3
    gone = before[1]
    r = _edit(client, edit_job, {"remove": [2]})
    assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
    st = _state(client, edit_job)
    slides = st["result"]["slides"]
    assert len(slides) == n - 1
    assert not any(abs(s["start"] - gone["start"]) < 0.01 for s in slides)
    _check_contiguous(slides, st["result"]["duration"])
    assert slides[0]["end"] == pytest.approx(before[2]["start"], abs=0.02), "previous slide must extend"
    _assert_outputs_match(client, st)


def test_edit_remove_then_add_in_one_request(client, edit_job):
    before = _state(client, edit_job)["result"]["slides"]
    n = len(before)
    first_start = before[0]["start"]
    # removes apply first and refer to the current list; then adds
    r = _edit(client, edit_job, {"add": [5.0], "remove": [1]})
    assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
    st = _state(client, edit_job)
    slides = st["result"]["slides"]
    assert len(slides) == n
    assert slides[0]["start"] == pytest.approx(5.0, abs=0.01) and slides[0]["manual"] is True
    assert not any(abs(s["start"] - first_start) < 0.01 for s in slides)
    _check_contiguous(slides, st["result"]["duration"])
    _assert_outputs_match(client, st)


@pytest.mark.parametrize("body", [{"add": [-1.0]}, {"add": [10_000.0]}, {"remove": [0]}, {"remove": [999]},
                                  {"remove": [-1]}],
                         ids=["negative-time", "after-end", "index-0", "index-999", "index-neg"])
def test_edit_bad_values_400_and_no_change(client, edit_job, body):
    before = _state(client, edit_job)["result"]["slides"]
    r = _edit(client, edit_job, body)
    assert r.status_code == 400, f"{body} -> {r.status_code} {r.text[:300]}"
    assert r.json().get("error")
    after = _state(client, edit_job)["result"]["slides"]
    assert [s["start"] for s in after] == [s["start"] for s in before], "rejected edit must not change slides"


def test_edit_409_when_job_failed(client, server):
    jid = _submit_json(client, url=server.url("/expired/media/index.m3u8"))
    assert wait_job(client, jid)["status"] == "failed"
    r = _edit(client, jid, {"add": [1.0]})
    assert r.status_code == 409, r.status_code


def test_edit_409_when_job_not_finished(client, server, videos):
    blocker = _submit_json(client, url=server.url("/media/index.m3u8"))     # occupies the single worker
    queued = _submit_file(client, videos["clean"]["path"])
    st = client.get(f"/api/jobs/{queued}").json()
    if st["status"] in ("queued", "running"):
        r = _edit(client, queued, {"add": [1.0]})
        assert r.status_code == 409, f"edit on a {st['status']} job -> {r.status_code}"
    _done(client, blocker)
    _done(client, queued)


# --------------------------------------------------------------------------- delete

def test_delete_removes_job_files(client, server, data_dir):
    jid = _submit_json(client, url=server.url("/media/index.m3u8"), skip_slides=True)
    st = _done(client, jid)
    video_url = st["result"]["video_url"]
    owned = [p for p in data_dir.rglob("*") if jid in str(p.relative_to(data_dir))]
    assert owned, "job files should live under the data dir"
    r = client.delete(f"/api/jobs/{jid}")
    assert r.status_code in (200, 202, 204), r.status_code
    assert client.get(video_url).status_code == 404
    left = [p for p in data_dir.rglob("*") if jid in str(p.relative_to(data_dir))]
    assert not left, f"files left after DELETE: {left[:5]}"


# --------------------------------------------------------------------------- fresh-app tests

def test_jobs_list_newest_first(server, tmp_path):
    from fastapi.testclient import TestClient
    with TestClient(make_app(tmp_path / "d", workers=1)) as c:
        ids = []
        for _ in range(3):
            ids.append(_submit_json(c, url=server.url("/expired/media/index.m3u8")))
            wait_job(c, ids[-1])
            time.sleep(1.1)
        r = c.get("/api/jobs")
        assert r.status_code == 200
        listed = [j["id"] for j in jobs_list(r.json()) if j["id"] in ids]
        assert listed == ids[::-1], f"expected newest first {ids[::-1]}, got {listed}"


def test_jobs_list_capped_at_50(server, tmp_path):
    from fastapi.testclient import TestClient
    with TestClient(make_app(tmp_path / "d", workers=1)) as c:
        ids = [_submit_json(c, url=server.url("/expired/media/index.m3u8")) for _ in range(53)]
        wait_job(c, ids[-1])
        listed = jobs_list(c.get("/api/jobs").json())
        assert 0 < len(listed) <= 50, len(listed)


def test_job_state_persisted_and_listed_after_restart(server, tmp_path):
    from fastapi.testclient import TestClient
    d = tmp_path / "d"
    with TestClient(make_app(d, workers=1)) as c:
        jid = _submit_json(c, url=server.url("/media/index.m3u8"), skip_slides=True)
        _done(c, jid)
    saved = [p for p in d.rglob("job.json") if jid in p.read_text()]
    assert saved, "job.json not written in the job dir"
    with TestClient(make_app(d, workers=1)) as c2:
        listed = [j["id"] for j in jobs_list(c2.get("/api/jobs").json())]
        assert jid in listed, "old job not listed after restart"


# --------------------------------------------------------------------------- Addendum 3: pasted text, confirm

@pytest.mark.parametrize("wrap", [
    "Here's the recording link: {u} - let me know!",
    "<{u}>",
    "{u}.",
    "  \n{u}\n  ",
    "slides page https://example.com/webinar and stream {u}, thanks",
], ids=["sentence", "angle-brackets", "trailing-dot", "whitespace", "prefers-m3u8"])
def test_url_extracted_from_pasted_text(client, server, wrap):
    url = server.url("/media/index.m3u8")
    jid = _submit_json(client, url=wrap.format(u=url), skip_slides=True)
    st = _done(client, jid)
    assert st["status"] == "done", st
    assert st["source"] == url


def test_pasted_text_without_link_400(client):
    r = client.post("/api/jobs", json={"url": "hi! the recording is on the usual page"})
    assert r.status_code == 400 and "http" in r.json()["error"]


def test_extract_link_unit():
    from slidepull.api.app import extract_link
    assert extract_link("see (https://a.example/x/index.m3u8?t=1&s=2).") == "https://a.example/x/index.m3u8?t=1&s=2"
    assert extract_link("*https://a.example/v.m3u8*") == "https://a.example/v.m3u8"
    assert extract_link("https://a.example/page https://b.example/v.m3u8") == "https://b.example/v.m3u8"
    assert extract_link("https://a.example/page, https://b.example/other") == "https://a.example/page"
    assert extract_link("blob:https://a.example/123") == "blob:https://a.example/123"
    assert extract_link("no link here") is None


@pytest.fixture()
def check_job(client, videos):
    """A done job whose slides 2 and 3 are flagged needs_check (set in slides.json, the source of truth)."""
    jid = _submit_file(client, videos["clean"]["path"], "confirm-me.mp4")
    _done(client, jid)
    store = client.app.state.store
    mpath = store.get(jid).dir / "slides" / "slides.json"
    m = json.loads(mpath.read_text())
    for s in m["slides"]:
        s["needs_check"] = s["index"] in (2, 3)
    mpath.write_text(json.dumps(m))
    return jid


def test_confirm_clears_check_flag(client, check_job):
    r = _edit(client, check_job, {"confirm": [2]})
    assert r.status_code == 200, r.text[:300]
    slides = r.json()["result"]["slides"]
    assert [s["needs_check"] for s in slides][1:3] == [False, True]
    assert r.json()["result"]["needs_check_count"] == 1
    st = _state(client, check_job)
    m = _assert_outputs_match(client, st)
    assert [s["needs_check"] for s in m["slides"]][1:3] == [False, True], "slides.json not re-exported"
    assert len(slides) == len(m["slides"])


def test_confirm_all(client, check_job):
    n = len(_state(client, check_job)["result"]["slides"])
    r = _edit(client, check_job, {"confirm_all": True})
    assert r.status_code == 200, r.text[:300]
    res = r.json()["result"]
    assert res["needs_check_count"] == 0 and len(res["slides"]) == n
    assert not any(s["needs_check"] for s in res["slides"])


@pytest.mark.parametrize("body", [{"confirm": [0]}, {"confirm": [999]}, {"confirm": ["two"]},
                                  {"confirm": 2}, {"confirm_all": "maybe"}, {"confirm_all": "yes"},
                                  {"confirm_all": 1}, {"confirm": 0}, {"confirm": False}, {"confirm": [True]},
                                  {"remove": [True]}, {"remove": 0}],
                         ids=["index-0", "index-999", "string", "not-a-list", "bad-bool", "yes-string",
                              "one", "zero", "false", "bool-in-list", "remove-bool", "remove-zero"])
def test_confirm_bad_values_400(client, check_job, body):
    before = _state(client, check_job)["result"]["slides"]
    r = _edit(client, check_job, body)
    assert r.status_code == 400, f"{body} -> {r.status_code} {r.text[:300]}"
    assert "True" not in r.json()["error"] and "False" not in r.json()["error"], r.json()["error"]
    after = _state(client, check_job)["result"]["slides"]
    assert [s["needs_check"] for s in after] == [s["needs_check"] for s in before]


def test_confirm_409_when_job_failed(client, server):
    jid = _submit_json(client, url=server.url("/expired/media/index.m3u8"))
    assert wait_job(client, jid)["status"] == "failed"
    assert _edit(client, jid, {"confirm_all": True}).status_code == 409
    assert _edit(client, jid, {"confirm": [1]}).status_code == 409


def test_status_reports_recording_length_and_timing(client, server):
    """Addendum 3: media_duration (once probed) + elapsed/stage_elapsed while running (null when finished)."""
    jid = _submit_json(client, url=server.url("/media/index.m3u8"), skip_slides=True)
    seen_running = []
    t0 = time.time()
    while time.time() - t0 < 120:
        st = client.get(f"/api/jobs/{jid}").json()
        assert "elapsed" in st and "stage_elapsed" in st and "media_duration" in st
        if st["status"] == "running" and st["elapsed"] is not None:
            seen_running.append(st)
        if st["status"] in ("done", "failed"):
            break
        time.sleep(0.05)
    assert st["status"] == "done", st
    assert st["media_duration"] == pytest.approx(st["result"]["duration"], abs=1.0)
    assert st["elapsed"] is None and st["stage_elapsed"] is None
    for s in seen_running:
        assert s["elapsed"] >= 0 and (s["stage_elapsed"] is None or 0 <= s["stage_elapsed"] <= s["elapsed"] + 0.2)


# --------------------------------------------------------------------------- Addendum 6: names

@pytest.mark.parametrize("label,expected", [
    ("https://cdn.example.com/webinars/q4-partner/master.m3u8", "Q4 partner"),
    ("https://x.example/recordings/Quarterly%20AI%20Webinar.mp4?sig=abc", "Quarterly AI Webinar"),
    ("My Webinar_2026.mp4", "My Webinar 2026"),
    ("IMG_4821.MOV", "IMG 4821"),
])
def test_friendly_titles(label, expected):
    from slidepull.api.jobs import make_title
    assert make_title(label) == expected


@pytest.mark.parametrize("label", ["https://cdn.example.com/a8F3kQ9zL2xMp/index.m3u8",
                                   "https://x.example/v/3f9a2b7c1d4e5f60/playlist.m3u8?t=1",
                                   "e3b0c44298fc1c149afbf4c8996fb924.mp4", "https://x.example/1080p/chunklist.m3u8", ""])
def test_titles_never_show_hashes(label):
    from slidepull.api.jobs import make_title
    t = make_title(label, ts=1765734480.0)
    assert re.fullmatch(r"Recording · \d{1,2} [A-Z][a-z]{2}, \d{2}:\d{2}", t), t


def test_rename_job_persists(data_dir, client, server):
    jid = _submit_json(client, url=server.url("/media/index.m3u8"), skip_slides=True)
    _done(client, jid)
    r = client.patch(f"/api/jobs/{jid}", json={"title": "  Board   update\n2026 "})
    assert r.status_code == 200 and r.json()["title"] == "Board update 2026"
    assert client.get(f"/api/jobs/{jid}").json()["title"] == "Board update 2026"
    rec = json.loads((data_dir / jid / "job.json").read_text())
    assert rec["title"] == "Board update 2026", "rename must be saved in job.json"
    assert any(j["title"] == "Board update 2026" for j in jobs_list(client.get("/api/jobs").json()))


@pytest.mark.parametrize("body", [{"title": ""}, {"title": "   "}, {"title": "x" * 121}, {"title": 5}, {}],
                         ids=["empty", "blank", "too-long", "number", "missing"])
def test_rename_bad_values_400(client, server, body):
    jid = _submit_json(client, url=server.url("/media/index.m3u8"), skip_slides=True)
    _done(client, jid)
    before = client.get(f"/api/jobs/{jid}").json()["title"]
    r = client.patch(f"/api/jobs/{jid}", json=body)
    assert r.status_code == 400 and r.json()["error"]
    assert client.get(f"/api/jobs/{jid}").json()["title"] == before


def test_rename_unknown_job_404(client):
    assert client.patch("/api/jobs/0123456789abcdef", json={"title": "x"}).status_code == 404


# ---------------------------------------------------------------- hosted (cloud) mode
def test_cloud_mode_trusts_no_one_and_uses_the_env_key(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from slidepull.api.app import create_app
    monkeypatch.setenv("SLIDEPULL_CLOUD", "1")
    monkeypatch.setenv("SLIDEPULL_ACCESS_KEY", "cloud-key-0123456789abcdef")
    app = create_app(data_dir=tmp_path)
    c = TestClient(app)  # TestClient looks like loopback; in cloud mode that earns nothing
    assert c.get("/api/jobs").status_code in (401, 403)
    assert c.get("/api/health").status_code in (200, 503)            # public: versions only
    r = c.get("/?key=cloud-key-0123456789abcdef", follow_redirects=False)
    assert r.status_code in (200, 302, 303, 307)
    assert c.get("/api/jobs").status_code == 200                      # the cookie now carries the key
    assert not (tmp_path / "access_key").exists()                    # never written to disk


def test_public_mode_needs_no_key(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from slidepull.api.app import create_app
    monkeypatch.setenv("SLIDEPULL_CLOUD", "1")
    monkeypatch.setenv("SLIDEPULL_PUBLIC", "1")
    c = TestClient(create_app(data_dir=tmp_path))
    assert c.get("/api/jobs").status_code == 200
    assert c.get("/").status_code == 200
