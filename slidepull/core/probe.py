"""Inspect HLS playlists (and video files) before doing any heavy work.

``probe_playlist`` only ever downloads *playlists* - never media segments - so
DRM and access problems are reported before anything big is fetched.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import m3u8

from .errors import (
    AccessDeniedError,
    ConversionError,
    DRMProtectedError,
    InvalidInputError,
)

#: Sent when the user did not provide their own User-Agent. Some CDNs reject
#: the default library user agents.
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0 Safari/537.36 SlidePull/0.1"
)
HTTP_TIMEOUT = 30  # seconds
MAX_PLAYLIST_BYTES = 20 * 1024 * 1024

VIDEO_EXTENSIONS = (".mp4", ".m4v", ".mov", ".mkv", ".webm", ".ts", ".avi")
PLAYLIST_EXTENSIONS = (".m3u8", ".m3u")

_ACCESS_DENIED_CODES = (401, 403, 410)
_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")
_ATTR_RE = re.compile(r'([A-Z0-9\-]+)=("[^"]*"|[^,]*)')


# --------------------------------------------------------------------------- #
# Data classes
# --------------------------------------------------------------------------- #
@dataclass
class Variant:
    uri: str
    bandwidth: int | None = None
    resolution: tuple[int, int] | None = None
    audio_group: str | None = None
    codecs: str | None = None


@dataclass
class PlaylistInfo:
    is_master: bool
    variants: list[Variant]
    chosen: Variant
    audio_uri: str | None
    duration: float
    encryption: str  # "none" | "aes-128"
    segment_count: int
    source: str = ""
    has_endlist: bool = True


@dataclass
class VideoInfo:
    duration: float
    width: int
    height: int
    has_audio: bool
    has_video: bool = True
    video_codec: str | None = None
    audio_codec: str | None = None
    fps: float | None = None
    format_name: str = ""


# --------------------------------------------------------------------------- #
# Small helpers shared by the other core modules
# --------------------------------------------------------------------------- #
def is_url(source: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(str(source))
    except ValueError:
        return False
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def redact_url(url: str) -> str:
    """Drop query string / fragment (they often carry access tokens)."""
    if not is_url(url):
        return str(url)
    p = urllib.parse.urlparse(url)
    return urllib.parse.urlunparse((p.scheme, p.netloc, p.path, "", "", ""))


def clean_headers(headers: dict | None) -> dict[str, str]:
    """Validate user supplied HTTP headers (no CR/LF injection)."""
    out: dict[str, str] = {}
    for name, value in (headers or {}).items():
        name = str(name).strip()
        value = "" if value is None else str(value).strip()
        if not name:
            continue
        if any(c in name for c in "\r\n:") or any(c in value for c in "\r\n"):
            raise InvalidInputError(
                f"The header '{name[:40]}' isn't valid. Use the form 'Name: value', one per line."
            )
        out[name] = value
    return out


def header_get(headers: dict[str, str], name: str) -> str | None:
    for k, v in headers.items():
        if k.lower() == name.lower():
            return v
    return None


def resolve_uri(base: str, ref: str) -> str:
    """Make ``ref`` absolute relative to the playlist it was found in."""
    ref = ref.strip()
    if _SCHEME_RE.match(ref) and not re.match(r"^[a-zA-Z]:[\\/]", ref):
        return ref  # already absolute (http:, https:, data:, file: ...)
    if is_url(base):
        return urllib.parse.urljoin(base, ref)
    if base.startswith("file://"):
        base = urllib.parse.unquote(urllib.parse.urlparse(base).path)
    if os.path.isabs(ref):
        return os.path.normpath(ref)
    return os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(base)), ref))


def bundled_tool_dirs() -> list[Path]:
    """Where a packaged app keeps its own ffmpeg / ffprobe (searched before PATH).

    * ``$SLIDEPULL_FFMPEG_DIR`` (explicit override)
    * PyInstaller: ``sys._MEIPASS/bin`` and ``<folder of the executable>/bin``
    * macOS .app bundle: ``Contents/Frameworks/bin``, ``Contents/Resources/bin``, ``Contents/MacOS/bin``
    """
    import sys
    dirs: list[Path] = []
    env = os.environ.get("SLIDEPULL_FFMPEG_DIR")
    if env:
        dirs.append(Path(env))
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        dirs.append(Path(meipass) / "bin")
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve()
        dirs.append(exe.parent / "bin")
        for parent in exe.parents:
            if parent.name == "Contents" and parent.parent.suffix == ".app":
                dirs += [parent / "Frameworks" / "bin", parent / "Resources" / "bin", parent / "MacOS" / "bin"]
                break
    out: list[Path] = []
    for d in dirs:
        if d not in out:
            out.append(d)
    return out


def find_tool(binary: str) -> str | None:
    """Full path of ``ffmpeg`` / ``ffprobe``: the app's bundled copy first, then PATH."""
    names = [binary + ".exe", binary] if os.name == "nt" else [binary]
    for d in bundled_tool_dirs():
        for n in names:
            cand = d / n
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
    return shutil.which(binary)


def _require(binary: str) -> str:
    path = find_tool(binary)
    if not path:
        raise ConversionError(
            f"{binary} isn't installed on this computer, and SlidePull needs it. "
            "Install ffmpeg (https://ffmpeg.org/download.html) and try again.",
        )
    return path


def ffmpeg_bin() -> str:
    return _require("ffmpeg")


def ffprobe_bin() -> str:
    return _require("ffprobe")


@functools.lru_cache(maxsize=1)
def ffmpeg_version() -> str | None:
    try:
        out = subprocess.run(
            [ffmpeg_bin(), "-hide_banner", "-version"],
            capture_output=True, text=True, timeout=15,
        ).stdout
    except Exception:
        return None
    m = re.search(r"ffmpeg version (\S+)", out)
    return m.group(1) if m else (out.splitlines()[0] if out else None)


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
def _http_error(code: int, url: str, what: str = "the playlist") -> Exception:
    shown = redact_url(url)
    if code in _ACCESS_DENIED_CODES:
        return AccessDeniedError(
            None,
            detail=f"HTTP {code} while fetching {what}: {shown}",
        )
    if code == 404:
        return InvalidInputError(
            "Nothing was found at that link (HTTP 404). Check that you copied the whole "
            "link, or re-copy it from your webinar platform.",
            detail=f"HTTP 404 while fetching {what}: {shown}",
        )
    if 400 <= code < 500:
        return InvalidInputError(
            f"The server rejected the request (HTTP {code}). Check the link and try again.",
            detail=f"HTTP {code} while fetching {what}: {shown}",
        )
    return ConversionError(
        f"The video server had a problem (HTTP {code}). Try again in a few minutes.",
        detail=f"HTTP {code} while fetching {what}: {shown}",
    )


def fetch_text(source: str, headers: dict | None = None, what: str = "the playlist") -> tuple[str, str]:
    """Return ``(text, final_location)`` of a URL or local file."""
    headers = clean_headers(headers)
    if is_url(source):
        req_headers = {"Accept": "*/*"}
        req_headers.update(headers)
        if not header_get(req_headers, "User-Agent"):
            req_headers["User-Agent"] = DEFAULT_USER_AGENT
        req = urllib.request.Request(source, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as resp:
                data = resp.read(MAX_PLAYLIST_BYTES + 1)
                final = resp.geturl() or source
        except urllib.error.HTTPError as e:
            raise _http_error(e.code, source, what) from None
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", e)
            if "timed out" in str(reason).lower():
                raise ConversionError(
                    "The video server took too long to answer. Check your connection and try again.",
                    detail=f"{reason} while fetching {what}: {redact_url(source)}",
                ) from None
            raise InvalidInputError(
                "We couldn't reach that link. Check that it is complete and that the "
                "server is online.",
                detail=f"{reason} while fetching {what}: {redact_url(source)}",
            ) from None
        except (TimeoutError, OSError) as e:
            raise ConversionError(
                "The connection to the video server failed. Check your connection and try again.",
                detail=f"{e} while fetching {what}: {redact_url(source)}",
            ) from None
        except ValueError as e:
            raise InvalidInputError("That link isn't valid.", detail=str(e)) from None
    else:
        path = Path(source)
        if str(source).startswith("file://"):
            path = Path(urllib.parse.unquote(urllib.parse.urlparse(source).path))
        path = path.expanduser()
        if not path.exists():
            raise InvalidInputError(
                f"We couldn't find the file '{path.name}'. Check the path and try again.",
                detail=str(path),
            )
        if not path.is_file():
            raise InvalidInputError(f"'{path.name}' is a folder, not a playlist or video file.")
        with open(path, "rb") as fh:
            data = fh.read(MAX_PLAYLIST_BYTES + 1)
        final = str(path.resolve())
    if len(data) > MAX_PLAYLIST_BYTES:
        raise InvalidInputError(
            "That doesn't look like a stream playlist (.m3u8) - it is far too large. "
            "If it is a video file, upload it as a video instead."
        )
    text = data.decode("utf-8-sig", errors="replace")
    return text, final


def _looks_like_playlist(text: str) -> bool:
    return text.lstrip("﻿ \t\r\n").startswith("#EXTM3U")


# --------------------------------------------------------------------------- #
# DRM / encryption inspection
# --------------------------------------------------------------------------- #
def _parse_attrs(attr_text: str) -> dict[str, str]:
    return {k: v.strip('"') for k, v in _ATTR_RE.findall(attr_text)}


def key_methods(text: str) -> list[tuple[str, str | None]]:
    """All (METHOD, KEYFORMAT) pairs of EXT-X-KEY / EXT-X-SESSION-KEY tags."""
    out = []
    for line in text.splitlines():
        line = line.strip()
        for tag in ("#EXT-X-KEY:", "#EXT-X-SESSION-KEY:"):
            if line.upper().startswith(tag):
                attrs = _parse_attrs(line[len(tag):])
                out.append((attrs.get("METHOD", "NONE").upper(), attrs.get("KEYFORMAT")))
    return out


def check_drm(text: str, where: str = "") -> str:
    """Raise DRMProtectedError for DRM keys; return "aes-128" or "none"."""
    enc = "none"
    for method, keyformat in key_methods(text):
        if method == "NONE":
            continue
        if keyformat is not None and keyformat.strip().lower() != "identity":
            raise DRMProtectedError(detail=f"KEYFORMAT={keyformat} {where}".strip())
        if method != "AES-128":
            raise DRMProtectedError(detail=f"METHOD={method} {where}".strip())
        enc = "aes-128"
    return enc


def relative_uris(text: str) -> list[str]:
    """URIs in a playlist that are relative (need a base URL to resolve)."""
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            for m in re.finditer(r'URI="([^"]*)"', s):
                if not _SCHEME_RE.match(m.group(1)):
                    out.append(m.group(1))
        elif not _SCHEME_RE.match(s):
            out.append(s)
    return out


def absolutize_playlist(text: str, base_url: str) -> str:
    """Rewrite every relative URI in ``text`` against ``base_url``.

    Used for uploaded ``.m3u8`` files whose segments live next to the original
    playlist on a web server.
    """
    out_lines = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out_lines.append(line)
            continue
        if s.startswith("#"):
            line = re.sub(
                r'URI="([^"]*)"',
                lambda m: 'URI="%s"' % urllib.parse.urljoin(base_url, m.group(1)),
                line,
            )
            out_lines.append(line)
        else:
            out_lines.append(urllib.parse.urljoin(base_url, s))
    return "\n".join(out_lines) + "\n"


# --------------------------------------------------------------------------- #
# probe_playlist
# --------------------------------------------------------------------------- #
_AUDIO_ONLY_CODECS = ("mp4a", "ac-3", "ec-3", "opus", "flac", "mp3", "alac", "dtsc")


def _has_video(v: Variant) -> bool:
    if v.resolution:
        return True
    if not v.codecs:
        return True  # unknown - assume video
    codecs = [c.strip().lower() for c in v.codecs.split(",") if c.strip()]
    return not all(c.startswith(_AUDIO_ONLY_CODECS) for c in codecs)


def _variant_key(v: Variant):
    area = v.resolution[0] * v.resolution[1] if v.resolution else 0
    return (_has_video(v), area, v.bandwidth or 0)


def _load_m3u8(text: str, where: str):
    try:
        return m3u8.loads(text)
    except Exception as e:  # malformed playlist
        raise InvalidInputError(
            "This playlist is damaged or in a format we don't understand.",
            detail=f"{where}: {e}",
        ) from None


def probe_playlist(source: str, headers: dict | None = None) -> PlaylistInfo:
    """Inspect an HLS playlist (URL or local path). Downloads playlists only."""
    source = str(source)
    if not source.strip():
        raise InvalidInputError("Please give a link to a stream (.m3u8) or a video file.")
    text, location = fetch_text(source, headers, "the playlist")
    if not _looks_like_playlist(text):
        raise InvalidInputError(
            "That isn't a stream playlist (.m3u8). Copy the link that ends in .m3u8, "
            "or upload the video file itself.",
            detail=f"content does not start with #EXTM3U: {redact_url(source)}",
        )
    # DRM must be detected before anything else (and before any segment).
    check_drm(text, "in master playlist")
    pl = _load_m3u8(text, "playlist")

    if pl.is_variant:
        variants = []
        for p in pl.playlists:
            si = p.stream_info
            res = tuple(si.resolution) if getattr(si, "resolution", None) else None
            variants.append(
                Variant(
                    uri=resolve_uri(location, p.uri),
                    bandwidth=getattr(si, "bandwidth", None),
                    resolution=res,  # type: ignore[arg-type]
                    audio_group=getattr(si, "audio", None),
                    codecs=getattr(si, "codecs", None),
                )
            )
        if not variants:
            raise InvalidInputError("This playlist doesn't list any video streams.")
        chosen = max(variants, key=_variant_key)
        audio_uri = None
        if chosen.audio_group:
            cands = [
                m for m in pl.media
                if (m.type or "").upper() == "AUDIO" and m.group_id == chosen.audio_group and m.uri
            ]
            if cands:
                default = [m for m in cands if (m.default or "").upper() == "YES"]
                audio_uri = resolve_uri(location, (default or cands)[0].uri)
        media_text, media_loc = fetch_text(chosen.uri, headers, "the video playlist")
        if not _looks_like_playlist(media_text):
            raise InvalidInputError(
                "The stream's video playlist is not valid.",
                detail=f"variant playlist does not start with #EXTM3U: {redact_url(chosen.uri)}",
            )
        encryption = check_drm(media_text, "in media playlist")
        media = _load_m3u8(media_text, "media playlist")
        if media.is_variant:
            raise InvalidInputError(
                "This playlist nests other playlists in a way we don't support. "
                "Try the link of a single quality level instead."
            )
        if audio_uri:
            audio_text, _ = fetch_text(audio_uri, headers, "the audio playlist")
            if _looks_like_playlist(audio_text):
                if check_drm(audio_text, "in audio playlist") == "aes-128":
                    encryption = "aes-128"
            else:
                audio_uri = None  # broken rendition: fall back to the variant's own audio
        chosen.uri = chosen.uri  # already absolute
        is_master = True
    else:
        media = pl
        media_text = text
        encryption = check_drm(media_text, "in media playlist")
        chosen = Variant(uri=location)
        variants = [chosen]
        audio_uri = None
        is_master = False

    segments = list(media.segments)
    if not segments:
        raise InvalidInputError(
            "This playlist doesn't contain any video segments. If the webinar is still "
            "live, wait until it has finished and re-copy the link."
        )
    duration = float(sum((s.duration or 0.0) for s in segments))
    return PlaylistInfo(
        is_master=is_master,
        variants=variants,
        chosen=chosen,
        audio_uri=audio_uri,
        duration=duration,
        encryption=encryption,
        segment_count=len(segments),
        source=source,
        has_endlist=bool(getattr(media, "is_endlist", True)),
    )


# --------------------------------------------------------------------------- #
# ffprobe for real video files
# --------------------------------------------------------------------------- #
def _fps(rate: str | None) -> float | None:
    try:
        num, den = (rate or "0/0").split("/")
        return float(num) / float(den) if float(den) else None
    except (ValueError, ZeroDivisionError):
        return None


def probe_video(path: str | os.PathLike) -> VideoInfo:
    """ffprobe a local video file. Raises InvalidInputError if unreadable."""
    path = Path(path)
    if not path.exists():
        raise InvalidInputError(
            f"We couldn't find the file '{path.name}'. Check the path and try again.",
            detail=str(path),
        )
    if not path.is_file():
        raise InvalidInputError(f"'{path.name}' is a folder, not a video file.")
    cmd = [
        ffprobe_bin(), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        raise InvalidInputError("We couldn't read this file (it took too long to open).") from None
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        data = {}
    streams = data.get("streams") or []
    fmt = data.get("format") or {}
    if proc.returncode != 0 or not fmt:
        raise InvalidInputError(
            f"'{path.name}' isn't a video file we can read. Upload an .mp4, .mov, .mkv "
            "or .webm file, or paste the stream link (.m3u8).",
            detail=(proc.stderr or "").strip()[-2000:],
        )
    v = next(
        (s for s in streams if s.get("codec_type") == "video"
         and not (s.get("disposition") or {}).get("attached_pic")),
        None,
    )
    a = next((s for s in streams if s.get("codec_type") == "audio"), None)
    duration = 0.0
    for cand in (fmt.get("duration"), (v or {}).get("duration"), (a or {}).get("duration")):
        try:
            if cand is not None and float(cand) > 0:
                duration = float(cand)
                break
        except (TypeError, ValueError):
            continue
    return VideoInfo(
        duration=duration,
        width=int((v or {}).get("width") or 0),
        height=int((v or {}).get("height") or 0),
        has_audio=a is not None,
        has_video=v is not None,
        video_codec=(v or {}).get("codec_name"),
        audio_codec=(a or {}).get("codec_name"),
        fps=_fps((v or {}).get("avg_frame_rate")) or _fps((v or {}).get("r_frame_rate")),
        format_name=fmt.get("format_name") or "",
    )


__all__ = [
    "Variant",
    "PlaylistInfo",
    "VideoInfo",
    "probe_playlist",
    "probe_video",
    "fetch_text",
    "is_url",
    "redact_url",
    "resolve_uri",
    "absolutize_playlist",
    "relative_uris",
    "check_drm",
    "clean_headers",
    "ffmpeg_version",
]
