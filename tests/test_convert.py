"""core/convert.py — SPEC 'core/convert.py' + Acceptance 'Converter' bullet."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import numpy as np
import pytest

from helpers import (dominant_freq, duration_of, extinf_sum, frame_distance, frame_md5s, grab_gray, load_gray,
                     mp4_top_level_boxes, streams)


@pytest.fixture(scope="module")
def convert():
    from slidepull.core.convert import convert_to_mp4
    return convert_to_mp4


@pytest.fixture(scope="module")
def errors():
    from slidepull.core import errors
    return errors


def _check_output(res, out: Path, expected_duration: float, width=1280, height=720, audio=True):
    assert out.is_file() and out.stat().st_size > 10_000, "output mp4 missing/empty"
    assert Path(res.path).resolve() == out.resolve()
    v = streams(out, "video")
    a = streams(out, "audio")
    assert len(v) == 1, f"expected exactly one video stream, got {len(v)}"
    assert (int(v[0]["width"]), int(v[0]["height"])) == (width, height)
    assert (res.width, res.height) == (width, height)
    assert bool(res.has_audio) is audio
    assert (len(a) >= 1) is audio, f"audio streams in output: {len(a)}"
    if audio:
        assert a[0]["codec_name"] == "aac"
    d = duration_of(out)
    assert abs(d - expected_duration) <= 1.0, f"duration {d:.2f}s vs playlist {expected_duration:.2f}s"
    assert res.duration == pytest.approx(d, abs=0.25), "ConvertResult.duration must come from ffprobe of output"
    assert res.size_bytes == out.stat().st_size


def test_convert_media_playlist_url(convert, server, fx, tmp_path):
    out = tmp_path / "out.mp4"
    res = convert(server.url("/media/index.m3u8"), out)
    _check_output(res, out, extinf_sum(Path(fx["www"]) / "media" / "index.m3u8"))


def test_convert_output_is_faststart(convert, server, tmp_path):
    out = tmp_path / "fs.mp4"
    convert(server.url("/media/index.m3u8"), out)
    boxes = mp4_top_level_boxes(out)
    assert "moov" in boxes and "mdat" in boxes
    assert boxes.index("moov") < boxes.index("mdat"), f"-movflags +faststart expected, boxes={boxes}"


def test_convert_uses_stream_copy_not_reencode(convert, server, videos, tmp_path):
    out = tmp_path / "copy.mp4"
    convert(server.url("/media/index.m3u8"), out)
    # decoded frames are bit-identical to the source only if packets were copied, not re-encoded
    assert frame_md5s(out) == frame_md5s(videos["clean"]["path"])


def test_convert_master_picks_720p(convert, server, tmp_path):
    out = tmp_path / "m.mp4"
    res = convert(server.url("/master/master.m3u8"), out)
    _check_output(res, out, 48.0)


def test_convert_separate_audio_rendition_is_muxed(convert, server, tmp_path):
    out = tmp_path / "alt.mp4"
    res = convert(server.url("/altaudio/master.m3u8"), out)
    _check_output(res, out, 48.0)
    # the DEFAULT=YES rendition (440 Hz) must be the one used, not the 880 Hz alternative
    f = dominant_freq(out)
    assert abs(f - 440) < 15, f"dominant audio frequency {f:.0f} Hz, expected the default 440 Hz rendition"


def test_convert_aes128_over_http(convert, server, videos, tmp_path):
    out = tmp_path / "aes.mp4"
    res = convert(server.url("/aes/index.m3u8"), out)
    _check_output(res, out, 48.0)
    # decrypted picture must be the real slide (slide 2 is on screen at 12 s)
    gt = load_gray(videos["clean"]["slide_images"][1])
    assert frame_distance(grab_gray(out, 12.0), gt) < 0.05


def test_convert_aes128_local_playlist(convert, fx, tmp_path):
    out = tmp_path / "aes_local.mp4"
    res = convert(str(Path(fx["www"]) / "aes" / "index.m3u8"), out)
    _check_output(res, out, 48.0)


def test_convert_local_playlist_relative_segments(convert, fx, tmp_path):
    # copy the tree somewhere else and run from an unrelated cwd: relative paths resolve to the playlist dir
    src = tmp_path / "rec"
    shutil.copytree(Path(fx["www"]) / "media", src)
    out = tmp_path / "local.mp4"
    cwd = os.getcwd()
    os.chdir("/")
    try:
        res = convert(str(src / "index.m3u8"), out)
    finally:
        os.chdir(cwd)
    _check_output(res, out, extinf_sum(src / "index.m3u8"))


def test_convert_cookie_header_passed_to_playlist_segments(convert, server, tmp_path):
    out = tmp_path / "cookie.mp4"
    before = len(server.requests("/cookie/media/", ".ts"))
    res = convert(server.url("/cookie/media/index.m3u8"), out, headers={"Cookie": "session=abc123"})
    _check_output(res, out, 48.0)
    segs = server.requests("/cookie/media/", ".ts")[before:]
    assert len(segs) >= 12
    assert all("session=abc123" in r["headers"].get("cookie", "") for r in segs)


def test_convert_cookie_header_passed_to_key(convert, server, tmp_path):
    out = tmp_path / "cookie_aes.mp4"
    before = len(server.requests("/cookie/aes/", ".key"))
    res = convert(server.url("/cookie/aes/index.m3u8"), out, headers={"Cookie": "session=abc123"})
    _check_output(res, out, 48.0)
    keys = server.requests("/cookie/aes/", ".key")[before:]
    assert keys and all("session=abc123" in r["headers"].get("cookie", "") for r in keys)


def test_convert_without_cookie_is_access_denied(convert, server, errors, tmp_path):
    with pytest.raises(errors.AccessDeniedError):
        convert(server.url("/cookie/media/index.m3u8"), tmp_path / "x.mp4")


@pytest.mark.parametrize("prefix", ["expired", "unauth", "gone"])
def test_convert_denied_playlist(convert, server, errors, tmp_path, prefix):
    with pytest.raises(errors.AccessDeniedError) as ei:
        convert(server.url(f"/{prefix}/media/index.m3u8"), tmp_path / "x.mp4")
    assert str(ei.value).strip()


def test_convert_denied_segment_is_access_denied(convert, server, errors, tmp_path):
    with pytest.raises(errors.AccessDeniedError):
        convert(server.url("/segexpired/media/index.m3u8"), tmp_path / "x.mp4")


def test_convert_denied_key_is_access_denied(convert, server, errors, tmp_path):
    with pytest.raises(errors.AccessDeniedError):
        convert(server.url("/keyexpired/aes/index.m3u8"), tmp_path / "x.mp4")


@pytest.mark.parametrize("playlist", ["drm/sample_aes.m3u8", "drm/sample_aes_ctr.m3u8",
                                      "drm/widevine_aes128.m3u8", "drm/master.m3u8"])
def test_convert_drm_raises_with_zero_segment_requests(convert, server, errors, tmp_path, playlist):
    before_ts = len(server.requests("/drm/", ".ts"))
    before_key = len(server.requests("/drm/", ".key"))
    with pytest.raises(errors.DRMProtectedError) as ei:
        convert(server.url("/" + playlist), tmp_path / "x.mp4")
    assert len(server.requests("/drm/", ".ts")) == before_ts, "segments were downloaded for a DRM stream"
    assert len(server.requests("/drm/", ".key")) == before_key, "DRM key was requested"
    msg = str(ei.value).lower()
    assert "drm" in msg and "export" in msg


def test_convert_html_is_invalid_input(convert, server, errors, tmp_path):
    with pytest.raises(errors.InvalidInputError):
        convert(server.url("/html/page.m3u8"), tmp_path / "x.mp4")


@pytest.mark.parametrize("which", ["text_file", "not_playlist", "missing"])
def test_convert_non_m3u8_is_invalid_input(convert, fx, errors, tmp_path, which):
    src = {"text_file": Path(fx["misc"]) / "notes.txt",
           "not_playlist": Path(fx["misc"]) / "not_a_playlist.m3u8",
           "missing": tmp_path / "nope" / "missing.m3u8"}[which]
    with pytest.raises(errors.InvalidInputError):
        convert(str(src), tmp_path / "x.mp4")


def test_convert_ffmpeg_failure_is_conversion_error(convert, server, errors, tmp_path):
    # valid playlist whose segments are random bytes -> ffmpeg fails "for any other reason"
    with pytest.raises(errors.ConversionError) as ei:
        convert(server.url("/garbage/index.m3u8"), tmp_path / "x.mp4")
    detail = getattr(ei.value, "detail", None)
    assert isinstance(detail, str) and detail.strip(), "ConversionError.detail must hold ffmpeg stderr lines"


def test_convert_progress_monotonic_ending_at_one(convert, server, tmp_path):
    seen = []
    convert(server.url("/media/index.m3u8"), tmp_path / "p.mp4", on_progress=seen.append)
    assert len(seen) >= 2, f"progress called {len(seen)} times"
    assert all(0.0 <= x <= 1.0 for x in seen), seen
    assert all(b >= a for a, b in zip(seen, seen[1:])), f"progress not monotonic: {seen}"
    assert seen[-1] == 1.0


@pytest.mark.parametrize("kind", ["mp4", "mkv", "mov"])
def test_convert_video_file_passthrough(convert, fx, videos, tmp_path, kind):
    src = {"mp4": videos["clean"]["path"], "mkv": fx["mkv"], "mov": fx["mov"]}[kind]
    out = tmp_path / "pass.mp4"
    res = convert(str(src), out)
    _check_output(res, out, 48.0)
    assert frame_md5s(out, 20) == frame_md5s(videos["clean"]["path"], 20), "video was re-encoded"
