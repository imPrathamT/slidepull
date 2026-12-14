"""core/probe.py + core/errors.py — SPEC 'core/probe.py' and 'core/errors.py'."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

from helpers import extinf_sum, segment_count

DRM_PLAYLISTS = ["drm/sample_aes.m3u8", "drm/sample_aes_ctr.m3u8", "drm/widevine_aes128.m3u8",
                 "drm/master.m3u8"]


@pytest.fixture(scope="module")
def probe():
    from slidepull.core.probe import probe_playlist
    return probe_playlist


@pytest.fixture(scope="module")
def errors():
    from slidepull.core import errors
    return errors


def test_error_hierarchy(errors):
    for name in ("InvalidInputError", "DRMProtectedError", "AccessDeniedError", "ConversionError",
                 "NoSlidesFoundError"):
        cls = getattr(errors, name)
        assert issubclass(cls, errors.SlidePullError), name
    assert issubclass(errors.SlidePullError, Exception)


def test_probe_media_playlist_url(probe, server, fx):
    url = server.url("/media/index.m3u8")
    info = probe(url)
    pl = Path(fx["www"]) / "media" / "index.m3u8"
    assert info.is_master is False
    assert info.chosen is not None
    assert info.chosen.uri == url
    assert info.duration == pytest.approx(extinf_sum(pl), abs=0.05)
    assert info.segment_count == segment_count(pl)
    assert info.encryption == "none"
    assert info.audio_uri is None


def test_probe_master_picks_highest_resolution(probe, server, fx):
    info = probe(server.url("/master/master.m3u8"))
    assert info.is_master is True
    assert len(info.variants) == 2
    for v in info.variants:
        assert v.uri.startswith(server.base + "/master/"), f"variant uri must be absolute: {v.uri}"
    assert {tuple(v.resolution) for v in info.variants} == {(640, 360), (1280, 720)}
    assert tuple(info.chosen.resolution) == (1280, 720)
    assert info.chosen.uri == server.url("/master/v720/index.m3u8")
    assert info.chosen.bandwidth == 2800000
    pl = Path(fx["www"]) / "master" / "v720" / "index.m3u8"
    assert info.duration == pytest.approx(extinf_sum(pl), abs=0.05)
    assert info.segment_count == segment_count(pl)


def test_probe_master_tiebreak_resolution_then_bandwidth(probe, server):
    # 360p claims the highest bandwidth; two 720p variants differ only in bandwidth.
    info = probe(server.url("/master/master_tiebreak.m3u8"))
    assert len(info.variants) == 3
    assert tuple(info.chosen.resolution) == (1280, 720)
    assert info.chosen.bandwidth == 3000000
    assert info.chosen.uri.endswith("v720/index.m3u8?b=3")


def test_probe_separate_audio_rendition_prefers_default(probe, server):
    info = probe(server.url("/altaudio/master.m3u8"))
    assert info.is_master is True
    assert info.chosen.audio_group == "aud"
    # the DEFAULT=YES rendition is listed second; it must still be preferred
    assert info.audio_uri == server.url("/altaudio/audio_en/index.m3u8")
    assert info.duration == pytest.approx(48.0, abs=0.5)


def test_probe_aes128_reports_encryption(probe, server):
    info = probe(server.url("/aes/index.m3u8"))
    assert info.encryption == "aes-128"
    assert info.segment_count == 12


def test_probe_local_playlist(probe, fx):
    pl = Path(fx["www"]) / "media" / "index.m3u8"
    info = probe(str(pl))
    assert info.is_master is False
    assert info.duration == pytest.approx(extinf_sum(pl), abs=0.05)
    assert info.segment_count == segment_count(pl)


def test_probe_local_master_variant_uris_absolute(probe, fx):
    pl = Path(fx["www"]) / "master" / "master.m3u8"
    info = probe(str(pl))
    assert info.is_master is True
    for v in info.variants:
        u = v.uri
        assert os.path.isabs(u) or u.startswith("file:"), f"variant uri not absolute: {u}"
    assert tuple(info.chosen.resolution) == (1280, 720)


def test_probe_passes_headers_to_master_and_variant(probe, server):
    info = probe(server.url("/cookie/master/master.m3u8"), headers={"Cookie": "session=abc123"})
    assert tuple(info.chosen.resolution) == (1280, 720)
    assert info.duration == pytest.approx(48.0, abs=0.5)


def test_probe_cookie_missing_is_access_denied(probe, server, errors):
    with pytest.raises(errors.AccessDeniedError):
        probe(server.url("/cookie/media/index.m3u8"))


@pytest.mark.parametrize("prefix", ["expired", "unauth", "gone"])  # 403, 401, 410
def test_probe_http_denied_statuses(probe, server, errors, prefix):
    with pytest.raises(errors.AccessDeniedError) as ei:
        probe(server.url(f"/{prefix}/media/index.m3u8"))
    assert str(ei.value).strip(), "error must carry a human-readable message"


@pytest.mark.parametrize("playlist", DRM_PLAYLISTS)
def test_probe_drm_raises_before_any_segment(probe, server, errors, playlist):
    before = len(server.requests("/drm/", ".ts"))
    with pytest.raises(errors.DRMProtectedError) as ei:
        probe(server.url("/" + playlist))
    assert len(server.requests("/drm/", ".ts")) == before, "DRM playlist: segments were fetched"
    msg = str(ei.value).lower()
    assert "drm" in msg and "export" in msg, f"DRM message should explain + say export instead: {msg!r}"


def test_probe_html_is_invalid_input(probe, server, errors):
    with pytest.raises(errors.InvalidInputError):
        probe(server.url("/html/page.m3u8"))


def test_probe_local_non_playlist_is_invalid_input(probe, fx, errors):
    with pytest.raises(errors.InvalidInputError):
        probe(str(Path(fx["misc"]) / "not_a_playlist.m3u8"))


@pytest.mark.parametrize("src", ["/definitely/not/here/rec.m3u8", "ftp://example.com/rec.m3u8", ""])
def test_probe_missing_or_bad_source_is_invalid_input(probe, errors, src):
    with pytest.raises(errors.InvalidInputError):
        probe(src)
