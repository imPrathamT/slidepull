"""What is this link / file? Decided by its content, never by its name.

``sniff_source`` reads the first 64 KB (a ranged GET for links) and the
Content-Type, then:

* ``#EXTM3U``                      -> ``"hls"``   (any extension, any content type)
* an ``<MPD`` document / dash+xml  -> ``"dash"``
* a web page, a picture, a PDF, plain text -> a friendly ``InvalidInputError``
* anything else is handed to ffprobe: a picture stream -> ``"media"``
  (mp4, mov, webm, mkv, avi, flv, wmv, mpeg-ts, 3gp, ogv, ...); audio only or
  unreadable -> a friendly ``InvalidInputError``.

DASH manifests are checked for DRM (``<ContentProtection>``) before any
segment is downloaded.
"""

from __future__ import annotations

import json
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

from .errors import AccessDeniedError, ConversionError, DRMProtectedError, InvalidInputError
from .probe import (
    DEFAULT_USER_AGENT,
    HTTP_TIMEOUT,
    _http_error,
    clean_headers,
    fetch_text,
    ffprobe_bin,
    header_get,
    is_url,
    redact_url,
)

HEAD_BYTES = 65536
PROTOCOL_WHITELIST = "file,http,https,tcp,tls,crypto,data,httpproxy"
_MPD_RE = re.compile(rb"<(?:[A-Za-z_][\w.-]*:)?MPD[\s>]")
_PROTECTION_RE = re.compile(r"<(?:[A-Za-z_][\w.-]*:)?ContentProtection\b", re.IGNORECASE)
_ACCESS_RE = re.compile(r"(HTTP error (401|403|410)\b|Server returned (401|403)\b|401 Unauthorized|"
                        r"403 Forbidden|410 Gone)", re.IGNORECASE)

#: Codecs every browser plays from an .mp4 (what we keep with a stream copy). HEVC and AV1
#: are converted: Chromium shows no picture for HEVC, older Safari can't decode AV1.
MP4_VIDEO_COPY = {"h264"}
MP4_AUDIO_COPY = {"aac", "mp3"}
#: Pixel formats browsers decode for those codecs (h264: 8-bit 4:2:0 only).
PIX_OK = {"h264": {"yuv420p", "yuvj420p"}}


@dataclass
class MediaInfo:
    """What ffprobe found in a media file / link / DASH manifest."""
    duration: float = 0.0
    width: int = 0
    height: int = 0
    video_index: int | None = None   # absolute stream index of the picture to keep
    audio_index: int | None = None
    video_codec: str | None = None
    audio_codec: str | None = None
    pix_fmt: str | None = None
    format_name: str = ""

    @property
    def has_video(self) -> bool:
        return self.video_index is not None

    def copy_video(self) -> bool:
        c = (self.video_codec or "").lower()
        return c in MP4_VIDEO_COPY and (self.pix_fmt is None or self.pix_fmt in PIX_OK.get(c, set()))

    def copy_audio(self) -> bool:
        return (self.audio_codec or "").lower() in MP4_AUDIO_COPY


@dataclass
class SourceInfo:
    kind: str                       # "hls" | "dash" | "media"
    source: str
    content_type: str = ""
    media: MediaInfo | None = None  # for "media" and "dash"
    manifest: str = ""              # DASH manifest text
    ranges: bool = True             # link: the server answers byte ranges (it can seek)
    notes: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Reading the first bytes
# --------------------------------------------------------------------------- #
def _request_headers(headers: dict[str, str], ranged: bool) -> dict[str, str]:
    h = {"Accept": "*/*"}
    h.update(headers)
    if not header_get(h, "User-Agent"):
        h["User-Agent"] = DEFAULT_USER_AGENT
    if ranged:
        h["Range"] = f"bytes=0-{HEAD_BYTES - 1}"
    return h


def read_head(source: str, headers: dict | None = None) -> tuple[bytes, str]:
    """(first bytes, content type) of a link or a local file."""
    head, ct, _ = read_head_ex(source, headers)
    return head, ct


def read_head_ex(source: str, headers: dict | None = None) -> tuple[bytes, str, bool]:
    """(first bytes, content type, server supports byte ranges) of a link or a local file."""
    headers = clean_headers(headers)
    if not is_url(source):
        p = Path(source).expanduser()
        if not p.exists():
            raise InvalidInputError(f"We couldn't find the file '{p.name}'. Check the path and try again.",
                                    detail=str(p))
        if not p.is_file():
            raise InvalidInputError(f"'{p.name}' is a folder, not a video file.")
        with open(p, "rb") as fh:
            return fh.read(HEAD_BYTES), "", True
    for ranged in (True, False):
        req = urllib.request.Request(source, headers=_request_headers(headers, ranged))
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                ranged_ok = ranged and getattr(resp, "status", 200) == 206
                return resp.read(HEAD_BYTES), (resp.headers.get("Content-Type") or "").lower(), ranged_ok
        except urllib.error.HTTPError as e:
            if ranged and e.code in (416, 501):
                continue  # server doesn't like ranges: ask for the whole thing (we read 64 KB)
            raise _http_error(e.code, source, "the link") from None
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", e)
            if "timed out" in str(reason).lower():
                raise ConversionError(
                    "The server took too long to answer. Check your connection and try again.",
                    detail=f"{reason}: {redact_url(source)}") from None
            raise InvalidInputError(
                "We couldn't reach that link. Check that it's complete and that the site is online.",
                detail=f"{reason}: {redact_url(source)}") from None
        except (TimeoutError, OSError) as e:
            raise ConversionError("The connection failed. Check your connection and try again.",
                                  detail=f"{e}: {redact_url(source)}") from None
        except ValueError as e:
            raise InvalidInputError("That link isn't valid.", detail=str(e)) from None
    raise InvalidInputError("We couldn't read that link.")  # pragma: no cover


def classify_head(head: bytes, content_type: str = "", name: str = "") -> str | None:
    """'hls', 'dash', or None (= ask ffprobe). Raises for things that clearly aren't videos."""
    body = head.lstrip(b"\xef\xbb\xbf \t\r\n")
    ct = content_type.split(";")[0].strip().lower()
    what = f"'{name}'" if name else "That link"
    if body.startswith(b"#EXTM3U"):
        return "hls"
    if _MPD_RE.search(body[:8192]) or ct == "application/dash+xml":
        return "dash"
    low = body[:2048].lower()
    if ct in ("text/html", "application/xhtml+xml") or low.startswith((b"<!doctype html", b"<html")) \
            or b"<html" in low or b"<body" in low:
        raise InvalidInputError(
            f"{what} is a web page, not a video. Open the page, start the recording, and copy the "
            "video's own link (see “Where do I find the link?”), or download the video and drop the file here.",
            detail=f"content-type={ct or '?'}")
    if ct.startswith("image/") or body.startswith((b"\x89PNG", b"\xff\xd8\xff", b"GIF8")) \
            or (body[:4] == b"RIFF" and body[8:12] == b"WEBP"):
        raise InvalidInputError(f"{what} is a picture, not a video. Use the recording itself.",
                                detail=f"content-type={ct or '?'}")
    if ct == "application/pdf" or body.startswith(b"%PDF"):
        raise InvalidInputError(f"{what} is a PDF document, not a video. Use the recording itself.")
    if ct.startswith("audio/") and ct != "audio/mpegurl":
        return None  # let ffprobe confirm (and give the audio-only message)
    if body and _looks_like_text(body[:4096]) and not ct.startswith("video/"):
        raise InvalidInputError(
            f"{what} is a text file, not a video or a stream playlist. Use the recording itself, "
            "or its stream link.", detail=f"content-type={ct or '?'}")
    return None


def _looks_like_text(b: bytes) -> bool:
    if b"\x00" in b:
        return False
    try:
        s = b.decode("utf-8")
    except UnicodeDecodeError:
        return False
    printable = sum(ch.isprintable() or ch in "\r\n\t" for ch in s)
    return printable >= 0.97 * max(1, len(s))


# --------------------------------------------------------------------------- #
# ffprobe
# --------------------------------------------------------------------------- #
def network_args(headers: dict[str, str]) -> list[str]:
    args = ["-rw_timeout", str(30_000_000)]
    args += ["-user_agent", header_get(headers, "User-Agent") or DEFAULT_USER_AGENT]
    rest = {k: v for k, v in headers.items() if k.lower() != "user-agent"}
    if rest:
        args += ["-headers", "".join(f"{k}: {v}\r\n" for k, v in rest.items())]
    return args


def probe_media(source: str, headers: dict | None = None, name: str = "") -> MediaInfo:
    """ffprobe a file, a media link or a DASH manifest; pick the best picture stream."""
    headers = clean_headers(headers)
    cmd = [ffprobe_bin(), "-v", "error", "-print_format", "json", "-show_format", "-show_streams"]
    if is_url(source):
        cmd += ["-protocol_whitelist", PROTOCOL_WHITELIST, *network_args(headers)]
    cmd.append(source)
    what = f"'{name}'" if name else ("That link" if is_url(source) else "That file")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        raise InvalidInputError(f"{what} took too long to open. Check it and try again.") from None
    err = proc.stderr or ""
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    fmt, streams = data.get("format") or {}, data.get("streams") or []
    if proc.returncode != 0 or not fmt:
        if _ACCESS_RE.search(err):
            raise AccessDeniedError(detail=err[-1500:])
        if "404" in err:
            raise InvalidInputError("Nothing was found at that link (HTTP 404). Check that you copied the "
                                    "whole link.", detail=err[-1500:])
        raise InvalidInputError(
            f"{what} isn't a video we can read. It may be damaged or not a video at all. "
            "Try another copy of the recording.", detail=err[-1500:])
    videos = [s for s in streams if s.get("codec_type") == "video"
              and not (s.get("disposition") or {}).get("attached_pic")]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    v = max(videos, key=lambda s: (int(s.get("height") or 0), int(s.get("bit_rate") or 0)), default=None)
    a = max(audios, key=lambda s: int(s.get("bit_rate") or 0), default=None) if audios else None
    duration = 0.0
    for cand in (fmt.get("duration"), (v or {}).get("duration"), (a or {}).get("duration")):
        try:
            if cand is not None and float(cand) > 0:
                duration = float(cand)
                break
        except (TypeError, ValueError):
            continue
    info = MediaInfo(duration=duration, width=int((v or {}).get("width") or 0),
                     height=int((v or {}).get("height") or 0),
                     video_index=int(v["index"]) if v is not None else None,
                     audio_index=int(a["index"]) if a is not None else None,
                     video_codec=(v or {}).get("codec_name"), audio_codec=(a or {}).get("codec_name"),
                     pix_fmt=(v or {}).get("pix_fmt"), format_name=fmt.get("format_name") or "")
    if not info.has_video:
        if a is not None:
            raise InvalidInputError(
                f"{what} is audio only: it has no picture, so there are no slides to find. "
                "Use the video recording instead.", detail=f"format={info.format_name}")
        raise InvalidInputError(f"{what} has no video picture, so there are no slides to find.")
    return info


# --------------------------------------------------------------------------- #
# DASH
# --------------------------------------------------------------------------- #
def check_dash_drm(text: str) -> None:
    if _PROTECTION_RE.search(text):
        raise DRMProtectedError(detail="DASH manifest has <ContentProtection> (CENC / Widevine / PlayReady)")


def probe_dash(source: str, headers: dict | None = None) -> SourceInfo:
    text, _ = fetch_text(source, headers, "the DASH manifest")
    if not _MPD_RE.search(text[:8192].encode("utf-8", "replace")):
        raise InvalidInputError("That isn't a DASH manifest (.mpd).")
    check_dash_drm(text)  # before ffprobe touches any segment
    media = probe_media(source, headers)
    return SourceInfo(kind="dash", source=source, media=media, manifest=text)


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def sniff_source(source: str, headers: dict | None = None) -> SourceInfo:
    """Classify a link or a local file by content. See the module docstring."""
    source = str(source)
    name = "" if is_url(source) else Path(source).name
    head, ct, ranges = read_head_ex(source, headers)
    if not head:
        raise InvalidInputError(f"'{name}' is empty." if name else "That link returned nothing.")
    kind = classify_head(head, ct, name)
    if kind == "hls":
        return SourceInfo(kind="hls", source=source, content_type=ct)
    if kind == "dash":
        return probe_dash(source, headers)
    return SourceInfo(kind="media", source=source, content_type=ct, ranges=ranges,
                      media=probe_media(source, headers, name))


def link_label(url: str) -> str:
    return redact_url(urllib.parse.unquote(url))


__all__ = ["SourceInfo", "MediaInfo", "sniff_source", "classify_head", "read_head", "probe_media",
           "probe_dash", "check_dash_drm", "network_args"]
