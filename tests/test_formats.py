"""Addendum 5: any recording format in, one browser-friendly .mp4 out, then slides as usual.

Fixtures (tests/.cache/www/formats/, built by make_fixtures._build_formats from a 640x360 h264/aac
copy of the 'clean' deck): webm (vp9/opus), mkv/mov/ts/3gp (h264, remux), hevc mkv (remux, hvc1),
avi (mpeg4), flv (flv1), ogv (theora), wmv, mpg (mpeg2), an HLS playlist with no extension / as .txt,
a DASH manifest (and one declaring DRM), a direct .mp4 link with a query string, a web page,
a picture and audio-only files.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from helpers import MIN_PR, pr_table, precision_recall

BROWSER_VIDEO = {"h264", "hevc", "av1"}
BROWSER_AUDIO = {"aac", "mp3"}


def _streams(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", "-show_format",
                          str(path)], capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def _check_mp4(path, src_duration, expect_video=None):
    d = _streams(path)
    assert "mp4" in d["format"]["format_name"], d["format"]["format_name"]
    v = next(s for s in d["streams"] if s["codec_type"] == "video")
    assert v["codec_name"] in BROWSER_VIDEO, v["codec_name"]
    if v["codec_name"] == "h264":
        assert v["pix_fmt"] in ("yuv420p", "yuvj420p"), v["pix_fmt"]
    if v["codec_name"] == "hevc":
        assert v["codec_tag_string"] == "hvc1", "HEVC must be tagged hvc1 for Safari"
    if expect_video:
        assert v["codec_name"] == expect_video
    for a in (s for s in d["streams"] if s["codec_type"] == "audio"):
        assert a["codec_name"] in BROWSER_AUDIO, a["codec_name"]
    assert abs(float(d["format"]["duration"]) - src_duration) <= 1.0
    with open(path, "rb") as fh:  # +faststart: the index (moov) comes before the media data
        head = fh.read(200_000)
    assert head.find(b"moov") != -1 and (head.find(b"mdat") == -1 or head.find(b"moov") < head.find(b"mdat"))
    return v["codec_name"]


@pytest.fixture(scope="module")
def conv():
    from slidepull.core.convert import convert_to_mp4
    return convert_to_mp4


@pytest.fixture(scope="module")
def detect():
    from slidepull.core.slides import detect_slides
    return detect_slides


def _src_duration(path):
    return float(_streams(path)["format"]["duration"])


def _assert_slides(detect, out, videos, name):
    slides = detect(out)
    exp = videos["clean"]["slides"]
    p, r, _ = precision_recall(exp, [s.start for s in slides])
    assert p >= MIN_PR and r >= MIN_PR, pr_table(f"{name}", exp, slides)


FORMAT_NAMES = ["webm_vp9_opus.webm", "h264.mkv", "h264.mov", "mpeg4.avi", "flv1.flv", "h264.ts", "h264.3gp",
                "theora.ogv", "wmv2.wmv", "mpeg2.mpg", "hevc.mkv"]


@pytest.mark.parametrize("name", FORMAT_NAMES)
def test_local_file_any_format(fx, videos, conv, detect, tmp_path, name):
    src = Path(fx["formats"]) / name
    out = tmp_path / "out.mp4"
    res = conv(src, out)
    in_v = next(s for s in _streams(src)["streams"] if s["codec_type"] == "video")["codec_name"]
    expect = fx["format_cases"][name]
    codec = _check_mp4(out, _src_duration(src), expect_video=in_v if expect == "remux" else "h264")
    if expect == "remux":
        assert not res.warnings, "a remux must not re-encode"
    else:
        assert codec == "h264" and res.warnings
    assert res.has_audio
    _assert_slides(detect, out, videos, name)


def test_file_name_doesnt_matter(fx, conv, tmp_path):
    """A webm called .mp4, and an mkv with no extension, are still read by content."""
    import shutil
    a = tmp_path / "actually_webm.mp4"
    shutil.copy(Path(fx["formats"]) / "webm_vp9_opus.webm", a)
    b = tmp_path / "noext"
    shutil.copy(Path(fx["formats"]) / "h264.mkv", b)
    for src in (a, b):
        out = tmp_path / (src.name + ".out.mp4")
        conv(src, out)
        _check_mp4(out, _src_duration(src))


# --------------------------------------------------------------------------- links

@pytest.mark.parametrize("path", ["/formats/hls/stream", "/formats/hls/playlist.txt"])
def test_hls_playlist_without_m3u8_name(server, conv, videos, detect, tmp_path, path):
    out = tmp_path / "hls.mp4"
    conv(server.url(path), out)
    _check_mp4(out, 48.0, expect_video="h264")
    _assert_slides(detect, out, videos, path)


def test_dash_manifest(server, conv, videos, detect, tmp_path, fx):
    out = tmp_path / "dash.mp4"
    res = conv(server.url("/formats/dash/manifest.mpd"), out)
    _check_mp4(out, _src_duration(Path(fx["formats"]) / "base_360p.mp4"), expect_video="h264")
    assert res.has_audio
    _assert_slides(detect, out, videos, "dash")


def test_dash_with_cookie_header(server, conv, tmp_path, fx):
    from slidepull.core.errors import AccessDeniedError
    url = server.url("/cookie/formats/dash/manifest.mpd")
    with pytest.raises(AccessDeniedError):
        conv(url, tmp_path / "no.mp4")
    out = tmp_path / "yes.mp4"
    conv(url, out, headers={"Cookie": fx["cookie"]})
    _check_mp4(out, 48.0)


def test_dash_drm_refused_before_any_segment(server, conv, tmp_path):
    from slidepull.core.errors import DRMProtectedError
    before = len(server.requests("/formats/dash/", ".m4s"))
    with pytest.raises(DRMProtectedError) as ei:
        conv(server.url("/formats/dash/drm.mpd"), tmp_path / "drm.mp4")
    assert "DRM" in ei.value.message or "protected" in ei.value.message.lower()
    assert len(server.requests("/formats/dash/", ".m4s")) == before, "no segment may be fetched"
    assert not (tmp_path / "drm.mp4").exists()


def test_direct_mp4_link_with_query(server, conv, tmp_path, videos, detect):
    out = tmp_path / "direct.mp4"
    res = conv(server.url("/formats/direct.mp4?token=abc123&expires=999"), out)
    _check_mp4(out, 48.0, expect_video="h264")
    assert not res.warnings
    _assert_slides(detect, out, videos, "direct link")


@pytest.mark.parametrize("path,words", [("/formats/page.html", "web page"), ("/html/page.m3u8", "web page"),
                                        ("/formats/picture.png", "picture"),
                                        ("/formats/audio_only.m4a", "audio only"),
                                        ("/formats/audio_only.mp3", "audio only")])
def test_links_that_are_not_videos(server, conv, tmp_path, path, words):
    from slidepull.core.errors import InvalidInputError
    with pytest.raises(InvalidInputError) as ei:
        conv(server.url(path), tmp_path / "x.mp4")
    assert words in ei.value.message, ei.value.message
    assert not (tmp_path / "x.mp4").exists()


@pytest.mark.parametrize("name,words", [("audio_only.m4a", "audio only"), ("audio_only.mp3", "audio only"),
                                        ("picture.png", "picture"), ("page.html", "web page")])
def test_local_files_that_are_not_videos(fx, conv, tmp_path, name, words):
    from slidepull.core.errors import InvalidInputError
    with pytest.raises(InvalidInputError) as ei:
        conv(Path(fx["formats"]) / name, tmp_path / "x.mp4")
    assert words in ei.value.message, ei.value.message


def test_sniff_classifies_by_content(server, fx):
    from slidepull.core.detect_source import sniff_source
    assert sniff_source(server.url("/formats/hls/stream")).kind == "hls"
    assert sniff_source(server.url("/formats/dash/manifest.mpd")).kind == "dash"
    s = sniff_source(server.url("/formats/direct.mp4?x=1"))
    assert s.kind == "media" and s.media.video_codec == "h264" and s.media.copy_video()
    w = sniff_source(str(Path(fx["formats"]) / "webm_vp9_opus.webm"))
    assert w.kind == "media" and not w.media.copy_video() and not w.media.copy_audio()


# --------------------------------------------------------------------------- pipeline + API

def test_pipeline_webm_end_to_end(fx, videos, tmp_path):
    from slidepull.core import pipeline
    events = []
    res = pipeline.run(str(Path(fx["formats"]) / "webm_vp9_opus.webm"), tmp_path, on_event=events.append)
    assert (tmp_path / "video.mp4").exists()
    p, r, _ = precision_recall(videos["clean"]["slides"], [s["start"] for s in res["slides"]])
    assert p >= MIN_PR and r >= MIN_PR
    probe_msgs = [e["message"] for e in events if e["stage"] == "probe"]
    assert any("Found a video" in m for m in probe_msgs), probe_msgs


def test_pipeline_audio_only_fails_clearly(fx, tmp_path):
    from slidepull.core import pipeline
    from slidepull.core.errors import InvalidInputError
    with pytest.raises(InvalidInputError) as ei:
        pipeline.run(str(Path(fx["formats"]) / "audio_only.mp3"), tmp_path)
    assert "no picture" in ei.value.message
    assert not (tmp_path / "video.mp4").exists()


@pytest.fixture(scope="module")
def client(tmp_path_factory):
    from fastapi.testclient import TestClient

    from helpers import make_app
    with TestClient(make_app(tmp_path_factory.mktemp("fmt") / "data", workers=1)) as c:
        yield c


@pytest.mark.parametrize("name", ["webm_vp9_opus.webm", "mpeg4.avi", "h264.3gp"])
def test_upload_any_video_format(client, fx, name):
    from helpers import wait_job
    with open(Path(fx["formats"]) / name, "rb") as f:
        r = client.post("/api/jobs", files={"file": (name, f, "application/octet-stream")})
    assert r.status_code == 202, r.text
    st = wait_job(client, r.json()["id"])
    assert st["status"] == "done", st
    assert st["result"]["slide_count"] >= 5


@pytest.mark.parametrize("name,words", [("audio_only.mp3", "audio only"), ("picture.png", "picture"),
                                        ("page.html", "web page")])
def test_upload_non_video_400(client, fx, name, words):
    with open(Path(fx["formats"]) / name, "rb") as f:
        r = client.post("/api/jobs", files={"file": (name, f, "application/octet-stream")})
    assert r.status_code == 400 and words in r.json()["error"], r.text


def test_upload_playlist_with_txt_name(client, fx, server):
    """An HLS playlist saved as .txt is still a playlist (relative pieces -> needs base_url)."""
    data = (Path(fx["www"]) / "formats" / "hls" / "playlist.txt").read_bytes()
    r = client.post("/api/jobs", files={"file": ("stream.txt", data, "text/plain")})
    assert r.status_code == 400 and "relative" in r.json()["error"]
    r = client.post("/api/jobs", files={"file": ("stream.txt", data, "text/plain")},
                    data={"base_url": server.url("/formats/hls/")})
    assert r.status_code == 202, r.text


def test_upload_dash_manifest_with_base_url(client, fx, server):
    from helpers import wait_job
    data = (Path(fx["www"]) / "formats" / "dash" / "manifest.mpd").read_bytes()
    r = client.post("/api/jobs", files={"file": ("manifest.mpd", data, "application/dash+xml")})
    assert r.status_code == 400 and "relative" in r.json()["error"]
    r = client.post("/api/jobs", files={"file": ("manifest.mpd", data, "application/dash+xml")},
                    data={"base_url": server.url("/formats/dash/")})
    assert r.status_code == 202, r.text
    assert wait_job(client, r.json()["id"])["status"] == "done"
    drm = (Path(fx["www"]) / "formats" / "dash" / "drm.mpd").read_bytes()
    r = client.post("/api/jobs", files={"file": ("drm.mpd", drm, "application/dash+xml")},
                    data={"base_url": server.url("/formats/dash/")})
    assert r.status_code == 400 and "DRM" in r.json()["error"]


def test_url_job_html_page_fails_friendly(client, server):
    from helpers import wait_job
    r = client.post("/api/jobs", json={"url": server.url("/formats/page.html")})
    st = wait_job(client, r.json()["id"])
    assert st["status"] == "failed" and "web page" in st["error"]


# --------------------------------------------------------------------------- round 5

def test_reencode_note_is_plain(fx, conv, tmp_path):
    res = conv(Path(fx["formats"]) / "webm_vp9_opus.webm", tmp_path / "o.mp4")
    assert res.warnings == ["Converted to a format that plays everywhere."]
    res = conv(Path(fx["formats"]) / "h264.mkv", tmp_path / "o2.mp4")
    assert res.warnings == [], "a plain copy needs no note"


@pytest.mark.parametrize("name", ["hevc.mkv"])
def test_hevc_becomes_h264(fx, conv, tmp_path, name):
    out = tmp_path / "o.mp4"
    conv(Path(fx["formats"]) / name, out)
    assert _check_mp4(out, _src_duration(Path(fx["formats"]) / name)) == "h264", \
        "HEVC must be converted: Chromium can't show its picture"


def test_av1_is_not_copied():
    from slidepull.core.detect_source import MediaInfo
    for codec in ("av1", "hevc", "vp9", "mpeg4"):
        assert not MediaInfo(video_index=0, video_codec=codec, pix_fmt="yuv420p").copy_video(), codec
    assert MediaInfo(video_index=0, video_codec="h264", pix_fmt="yuv420p").copy_video()
    assert not MediaInfo(video_index=0, video_codec="h264", pix_fmt="yuv444p").copy_video()


def test_moov_at_end_from_server_without_range(server, conv, detect, videos, fx, tmp_path):
    """The test server ignores Range (always 200, whole file): an mp4 whose index is at the end
    must be downloaded first and still convert with its picture."""
    from slidepull.core.detect_source import sniff_source
    url = server.url("/formats/moov_end.mp4?sig=1")
    assert sniff_source(url).ranges is False
    out = tmp_path / "o.mp4"
    res = conv(url, out)
    assert res.width == 640 and res.height == 360
    _check_mp4(out, _src_duration(Path(fx["formats"]) / "moov_end.mp4"), expect_video="h264")
    _assert_slides(detect, out, videos, "moov at end, no Range")
    assert not list(tmp_path.glob("*.download")), "the temporary download must be removed"



def _range_server(root: Path):
    import http.server
    import threading

    class H(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            path = Path(self.translate_path(self.path.split("?")[0]))
            if not path.is_file():
                return self.send_error(404)
            data = path.read_bytes()
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                a, _, b = rng[6:].partition("-")
                a = int(a or 0)
                b = int(b) if b else len(data) - 1
                part = data[a:b + 1]
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {a}-{a + len(part) - 1}/{len(data)}")
            else:
                part = data
                self.send_response(200)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", "video/mp4")
            self.send_header("Content-Length", str(len(part)))
            self.end_headers()
            self.wfile.write(part)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0),
                                          lambda *a, **k: H(*a, directory=str(root), **k))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_moov_at_end_from_server_with_range(fx, conv, tmp_path):
    from slidepull.core.detect_source import sniff_source
    srv = _range_server(Path(fx["formats"]))
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/moov_end.mp4"
        assert sniff_source(url).ranges is True
        out = tmp_path / "o.mp4"
        res = conv(url, out)
        assert res.width == 640
        _check_mp4(out, _src_duration(Path(fx["formats"]) / "moov_end.mp4"), expect_video="h264")
    finally:
        srv.shutdown()
