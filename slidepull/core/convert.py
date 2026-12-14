"""Step 1: turn any recording into a single .mp4 that plays in a browser.

The input is classified by content (see ``detect_source``): an HLS playlist, a
DASH manifest, or a media file/link in any container. HLS is always a stream
copy (as before). DASH and media files keep the picture as-is when it is
H.264 (8-bit 4:2:0), HEVC (tagged hvc1) or AV1, and keep AAC/MP3 sound; other
sound is converted to AAC, other pictures are re-encoded (H.264, yuv420p).
"""

from __future__ import annotations

import collections
import os
import re
import subprocess
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .errors import AccessDeniedError, ConversionError, InvalidInputError, SlidePullError
from .detect_source import SourceInfo, network_args, probe_media, sniff_source
from .probe import (
    DEFAULT_USER_AGENT,
    PlaylistInfo,
    clean_headers,
    ffmpeg_bin,
    header_get,
    is_url,
    probe_playlist,
    probe_video,
    redact_url,
)

ProgressFn = Callable[[float], None]

PROTOCOL_WHITELIST = "file,http,https,tcp,tls,crypto,data,httpproxy"
RW_TIMEOUT_US = str(30_000_000)  # 30 s without data -> give up

_ACCESS_RE = re.compile(
    r"(HTTP error (401|403|410)\b|Server returned (401|403)\b|"
    r"401 Unauthorized|403 Forbidden|410 Gone)",
    re.IGNORECASE,
)
_SKIP_RE = re.compile(r"failed too many times, skipping", re.IGNORECASE)
_KEY_FAIL_RE = re.compile(r"Unable to open key file", re.IGNORECASE)
_NETWORK_RE = re.compile(
    r"(Connection reset|Connection refused|Connection timed out|timed out|"
    r"Network is unreachable|Temporary failure in name resolution|I/O error|"
    r"Input/output error|Broken pipe)",
    re.IGNORECASE,
)
_NO_VIDEO_RE = re.compile(r"Stream map '0:v:0' matches no streams", re.IGNORECASE)


@dataclass
class ConvertResult:
    path: Path
    duration: float
    width: int
    height: int
    has_audio: bool
    size_bytes: int
    warnings: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# ffmpeg runner with progress
# --------------------------------------------------------------------------- #
class _Monotonic:
    """Wrap an on_progress callback so it only ever moves forward."""

    def __init__(self, fn: ProgressFn | None):
        self.fn = fn
        self.last = -1.0
        self.last_call = 0.0

    def __call__(self, value: float, force: bool = False) -> None:
        if self.fn is None:
            return
        value = max(0.0, min(1.0, float(value)))
        if value < self.last:
            return
        now = time.monotonic()
        if not force and value - self.last < 0.002 and now - self.last_call < 1.0:
            return
        self.last = value
        self.last_call = now
        self.fn(value)


def _parse_out_time(key: str, value: str) -> float | None:
    if value in ("N/A", ""):
        return None
    try:
        if key in ("out_time_us", "out_time_ms"):  # both are microseconds in ffmpeg
            return int(value) / 1_000_000
        if key == "out_time":
            h, m, s = value.split(":")
            return int(h) * 3600 + int(m) * 60 + float(s)
    except ValueError:
        return None
    return None


def run_ffmpeg(
    args: list[str],
    duration: float | None,
    on_progress: Callable[[float], None] | None = None,
    span: tuple[float, float] = (0.0, 0.99),
) -> tuple[int, list[str]]:
    """Run ffmpeg with ``-progress pipe:1``; return (returncode, stderr tail).

    ``on_progress`` receives values scaled into ``span``. The process is
    always killed if the callback (or anything else) raises.
    """
    cmd = [
        ffmpeg_bin(), "-hide_banner", "-nostdin", "-y", "-loglevel", "warning",
        "-progress", "pipe:1", "-nostats", *args,
    ]
    tail: collections.deque[str] = collections.deque(maxlen=400)
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
        text=True, errors="replace", bufsize=1,
    )

    def _drain() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            line = line.rstrip()
            if line:
                tail.append(line)

    t = threading.Thread(target=_drain, daemon=True)
    t.start()
    lo, hi = span
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            key, _, value = line.strip().partition("=")
            if key in ("out_time_us", "out_time_ms", "out_time") and on_progress and duration:
                secs = _parse_out_time(key, value)
                if secs is not None and secs >= 0:
                    frac = min(secs / duration, 1.0)
                    on_progress(lo + (hi - lo) * frac)
        proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        t.join(timeout=5)
    return proc.returncode, list(tail)


def _detail(lines: list[str], n: int = 15) -> str:
    return "\n".join(lines[-n:])


# --------------------------------------------------------------------------- #
# Input argument builders
# --------------------------------------------------------------------------- #
def _network_input_args(headers: dict[str, str]) -> list[str]:
    args = ["-rw_timeout", RW_TIMEOUT_US]
    ua = header_get(headers, "User-Agent") or DEFAULT_USER_AGENT
    args += ["-user_agent", ua]
    rest = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
    if rest:
        args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in rest.items())]
    return args


def _hls_input_args(uri: str, headers: dict[str, str], live: bool) -> list[str]:
    args = ["-protocol_whitelist", PROTOCOL_WHITELIST, "-allowed_extensions", "ALL"]
    if is_url(uri):
        args += _network_input_args(headers)
        args += ["-seg_max_retry", "2"]
    if live:
        args += ["-live_start_index", "0", "-m3u8_hold_counters", "2", "-max_reload", "3"]
    # Force the HLS reader: the content decides, not the name or the server's content type.
    args += ["-f", "hls", "-i", uri]
    return args


def _audio_is_aac(codecs: str | None) -> bool | None:
    """True/False if the CODECS attribute tells us, None if unknown."""
    if not codecs:
        return None
    cs = [c.strip().lower() for c in codecs.split(",")]
    audio = [c for c in cs if c.startswith(("mp4a", "ac-3", "ec-3", "opus", "flac", "mp3"))]
    if not audio:
        return None
    # mp4a.40.x is AAC; mp4a.40.34 / mp4a.6b are MP3
    return any(c.startswith("mp4a.40") and c not in ("mp4a.40.34",) for c in audio)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #
def convert_to_mp4(
    source: str | os.PathLike,
    out_path: str | os.PathLike,
    headers: dict | None = None,
    on_progress: ProgressFn | None = None,
    *,
    info: PlaylistInfo | None = None,
    source_info: SourceInfo | None = None,
) -> ConvertResult:
    """Convert an HLS playlist, a DASH manifest or any video file/link to ``out_path``.

    ``info`` (an already probed HLS playlist) or ``source_info`` (from
    ``sniff_source``) skip probing the source again."""
    source = str(source)
    out_path = Path(out_path)
    headers = clean_headers(headers)
    progress = _Monotonic(on_progress)
    if not source.strip():
        raise InvalidInputError("Please give a link to the recording, or a video file.")

    if not is_url(source):
        if re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", source) and not source.startswith("file://"):
            raise InvalidInputError(
                "Only http:// and https:// links work. Copy the recording's link that starts with https://."
            )
        if source.startswith("file://"):
            source = urllib.parse.unquote(urllib.parse.urlparse(source).path)
        source = str(Path(source).expanduser())
    if info is not None:
        kind = "hls"
    else:
        if source_info is None:
            source_info = sniff_source(source, headers)
        kind = source_info.kind

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.stem + ".part" + ".mp4")
    dl = out_path.with_name(out_path.stem + ".download")
    progress(0.0, force=True)
    try:
        if kind == "hls":
            warnings = _convert_playlist(source, tmp, headers, progress, info)
        elif is_url(source) and kind == "media" and not source_info.ranges:
            # The server can't jump around in the file (no byte ranges): an mp4/mov with
            # its index at the end can't be read while streaming. Fetch it whole first.
            warnings = _download_then_convert(source, dl, tmp, headers, progress)
        else:
            warnings = _convert_media(source, tmp, headers, progress, source_info)
            if is_url(source) and kind == "media" and not _has_picture(tmp):
                warnings = _download_then_convert(source, dl, tmp, headers, progress)
        if not tmp.exists() or tmp.stat().st_size == 0:
            raise ConversionError(detail="ffmpeg produced no output file")
        os.replace(tmp, out_path)
    finally:
        for f in (tmp, dl):
            if f.exists():
                try:
                    f.unlink()
                except OSError:
                    pass

    vi = probe_video(out_path)
    if not vi.has_video:
        raise ConversionError(
            "The converted file has no picture. The recording may be audio only.",
        )
    progress(1.0, force=True)
    return ConvertResult(
        path=out_path,
        duration=vi.duration,
        width=vi.width,
        height=vi.height,
        has_audio=vi.has_audio,
        size_bytes=out_path.stat().st_size,
        warnings=warnings,
    )


def _classify_failure(lines: list[str], what: str = "stream") -> SlidePullError:
    text = "\n".join(lines)
    if _ACCESS_RE.search(text):
        return AccessDeniedError(detail=_detail(lines))
    if _NO_VIDEO_RE.search(text):
        return InvalidInputError(
            f"This {what} has no video picture (it may be audio-only), so there's nothing to convert.",
            detail=_detail(lines),
        )
    if _KEY_FAIL_RE.search(text):
        return ConversionError(
            "We couldn't download the decryption key for this stream. The link may have "
            "expired - re-copy it from your webinar platform and try again.",
            detail=_detail(lines),
        )
    if _NETWORK_RE.search(text):
        return ConversionError(
            "The download was interrupted by a network problem. Check your connection and try again.",
            detail=_detail(lines),
        )
    return ConversionError(detail=_detail(lines))


def _convert_playlist(
    source: str,
    tmp: Path,
    headers: dict[str, str],
    progress: _Monotonic,
    info: PlaylistInfo | None,
) -> list[str]:
    if info is None:
        info = probe_playlist(source, headers)
    live = not info.has_endlist
    inputs = _hls_input_args(info.chosen.uri, headers, live)
    if info.audio_uri:
        inputs += _hls_input_args(info.audio_uri, headers, live)
        maps = ["-map", "0:v:0", "-map", "1:a:0"]
    else:
        maps = ["-map", "0:v:0", "-map", "0:a:0?"]
    aac = _audio_is_aac(info.chosen.codecs)
    use_bsf = aac is not False  # unknown -> try with it, retry without
    duration = info.duration or None
    warnings: list[str] = []

    attempts = 0
    while True:
        attempts += 1
        args = list(inputs) + maps + ["-c", "copy"]
        if use_bsf:
            args += ["-bsf:a", "aac_adtstoasc"]
        args += ["-movflags", "+faststart", "-f", "mp4", str(tmp)]
        code, lines = run_ffmpeg(args, duration, progress, span=(0.0, 0.99))
        text = "\n".join(lines)
        skipped = len(_SKIP_RE.findall(text))
        if code == 0 and tmp.exists() and tmp.stat().st_size > 0:
            if _ACCESS_RE.search(text) and skipped:
                raise AccessDeniedError(
                    "Part of the recording was refused by the server (the link expired or "
                    "needs your login while downloading). Re-copy the link and try again.",
                    detail=_detail(lines),
                )
            if skipped:
                limit = max(1, int(info.segment_count * 0.02))
                if skipped > limit:
                    raise ConversionError(
                        f"{skipped} pieces of the recording couldn't be downloaded, so the "
                        "video would have gaps. Try again; if it keeps failing, re-copy the link.",
                        detail=_detail(lines),
                    )
                warnings.append(
                    f"{skipped} short piece(s) of the stream couldn't be downloaded and were skipped."
                )
            return warnings
        if use_bsf and "aac_adtstoasc" in text:
            use_bsf = False
            continue
        err = _classify_failure(lines)
        if (
            attempts < 2
            and isinstance(err, ConversionError)
            and _NETWORK_RE.search(text)
            and not isinstance(err, AccessDeniedError)
        ):
            time.sleep(1.0)
            continue
        raise err


def _has_picture(path: Path) -> bool:
    try:
        return path.exists() and path.stat().st_size > 0 and probe_video(path).has_video
    except SlidePullError:
        return False


def _download(url: str, dest: Path, headers: dict[str, str], progress: _Monotonic,
              span: tuple[float, float]) -> None:
    """Fetch a whole file (with the user's headers), reporting progress in ``span``."""
    import urllib.error
    import urllib.request

    from .probe import HTTP_TIMEOUT, _http_error, header_get
    h = {"Accept": "*/*", **headers}
    if not header_get(h, "User-Agent"):
        h["User-Agent"] = DEFAULT_USER_AGENT
    lo, hi = span
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=HTTP_TIMEOUT) as resp, \
                open(dest, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or 0)
            got = 0
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
                got += len(chunk)
                if total:
                    progress(lo + (hi - lo) * min(1.0, got / total))
    except urllib.error.HTTPError as e:
        raise _http_error(e.code, url, "the video") from None
    except (urllib.error.URLError, OSError) as e:
        raise ConversionError("The download was interrupted by a network problem. Check your connection "
                              "and try again.", detail=f"{e}: {redact_url(url)}") from None


def _download_then_convert(url: str, dl: Path, tmp: Path, headers: dict[str, str],
                           progress: _Monotonic) -> list[str]:
    _download(url, dl, headers, progress, (0.0, 0.6))
    local = SourceInfo(kind="media", source=str(dl), media=probe_media(str(dl), name="the downloaded video"))
    if tmp.exists():
        tmp.unlink()
    sub = _Monotonic(lambda f: progress(0.6 + 0.39 * f))
    return _convert_media(str(dl), tmp, {}, sub, local)


def _convert_media(source: str, tmp: Path, headers: dict[str, str], progress: _Monotonic,
                   sinfo: SourceInfo) -> list[str]:
    """A media file / link or a DASH manifest -> mp4 (copy what browsers play, convert the rest)."""
    media = sinfo.media or probe_media(source, headers)
    if is_url(source):
        in_args = ["-protocol_whitelist", PROTOCOL_WHITELIST, *network_args(headers), "-i", source]
    else:
        in_args = ["-i", source]
    duration = media.duration or None
    maps = ["-map", f"0:{media.video_index}"]
    maps += ["-map", f"0:{media.audio_index}"] if media.audio_index is not None else []
    kind = "stream" if sinfo.kind == "dash" else ("link" if is_url(source) else "file")

    copy_v, copy_a = media.copy_video(), media.copy_audio()
    v_copy = ["-c:v", "copy"] + (["-tag:v", "hvc1"] if (media.video_codec or "") == "hevc" else [])
    v_enc = ["-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
             "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2"]
    a_copy = ["-c:a", "copy"] + (["-bsf:a", "aac_adtstoasc"] if (media.audio_codec or "") == "aac" else [])
    a_enc = ["-c:a", "aac", "-b:a", "160k"]
    tail_args = ["-dn", "-sn", "-movflags", "+faststart", "-f", "mp4", str(tmp)]
    plans = []
    if copy_v:
        plans.append((v_copy, a_copy if copy_a else a_enc))
    plans.append((v_enc, a_copy if copy_a else a_enc))
    plans.append((v_enc, a_enc))
    lines: list[str] = []
    seen = set()
    for v_args, a_args in plans:
        key = (tuple(v_args), tuple(a_args))
        if key in seen:
            continue
        seen.add(key)
        args = list(in_args) + maps + v_args + (a_args if media.audio_index is not None else []) + tail_args
        code, lines = run_ffmpeg(args, duration, progress, span=(0.0, 0.99))
        if code == 0 and tmp.exists() and tmp.stat().st_size > 0:
            # only mention a real re-encode of the picture, in plain words
            return ["Converted to a format that plays everywhere."] if v_args is v_enc else []
        text = "\n".join(lines)
        if _ACCESS_RE.search(text) or _NO_VIDEO_RE.search(text):
            raise _classify_failure(lines, kind)
    err = _classify_failure(lines, kind)
    if isinstance(err, ConversionError) and not is_url(source):
        err = InvalidInputError(
            f"We couldn't convert '{Path(source).name}'. It may be damaged. Try exporting the "
            "recording again, then drop the new file here.",
            detail=err.detail,
        )
    raise err


__all__ = ["ConvertResult", "convert_to_mp4", "run_ffmpeg"]
