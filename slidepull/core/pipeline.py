"""probe -> convert -> detect -> export, with one overall progress stream."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import zipfile
from pathlib import Path
from typing import Callable

from .convert import convert_to_mp4
from .errors import InvalidInputError, NoSlidesFoundError
from .export import export_slides, normalize_formats, slide_filename, write_pptx
from .probe import (
    PlaylistInfo,
    probe_playlist,
    probe_video,
    redact_url,
)
from .detect_source import sniff_source
from .slides import Slide, SlideOptions, analyze_video

EventFn = Callable[[dict], None]

#: Overall progress weights of each stage.
WEIGHTS = {"probe": (0.0, 0.05), "convert": (0.05, 0.60), "detect": (0.60, 0.90), "export": (0.90, 1.0)}


def fmt_time(seconds: float) -> str:
    seconds = int(round(max(0.0, seconds)))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


class _Events:
    """Turn per-stage progress into monotonic overall events."""

    def __init__(self, on_event: EventFn | None, weights=WEIGHTS):
        self.on_event = on_event
        self.weights = weights
        self.overall = 0.0
        self.stage = None
        self.message = ""

    def emit(self, stage: str, frac: float, message: str | None = None, force: bool = False,
             extra: dict | None = None):
        lo, hi = self.weights[stage]
        value = lo + (hi - lo) * max(0.0, min(1.0, frac))
        value = max(value, self.overall)
        changed = stage != self.stage or (message is not None and message != self.message)
        if not (force or changed or value - self.overall >= 0.004):
            return
        self.overall = value
        self.stage = stage
        if message is not None:
            self.message = message
        if self.on_event:
            ev = {"stage": stage, "progress": round(value, 4), "message": self.message,
                  "stage_progress": round(max(0.0, min(1.0, frac)), 4)}
            if extra:
                ev.update(extra)
            self.on_event(ev)


def _options(slide_options) -> SlideOptions:
    if slide_options is None:
        return SlideOptions()
    if isinstance(slide_options, dict):
        return SlideOptions.from_dict(slide_options)
    return slide_options.validated()


def make_zip(slides_dir: Path, zip_path: Path) -> Path:
    tmp = zip_path.with_suffix(".zip.part")
    files = sorted(p for p in slides_dir.iterdir() if p.is_file() and not p.name.endswith(".part"))
    with zipfile.ZipFile(tmp, "w") as zf:
        for p in files:
            method = zipfile.ZIP_STORED if p.suffix.lower() in (".png", ".pdf") else zipfile.ZIP_DEFLATED
            zf.write(p, arcname=p.name, compress_type=method)
    os.replace(tmp, zip_path)
    return zip_path


def _result(out_dir: Path, manifest: dict, convert_info: dict | None, zip_path: Path | None) -> dict:
    res = dict(manifest)
    video = out_dir / "video.mp4"
    pdf = out_dir / "slides" / "slides.pdf"
    res["video"] = str(video)
    res["zip"] = str(zip_path) if zip_path else None
    res["pdf"] = str(pdf) if pdf.exists() else None
    pptx = out_dir / "slides" / "slides.pptx"
    res["pptx"] = str(pptx) if pptx.exists() else None
    res["slides_dir"] = str(out_dir / "slides")
    if convert_info:
        res.update(convert_info)
    res.setdefault("duration", manifest.get("video_duration"))
    return res


def _detect_and_export(out_dir: Path, opts: SlideOptions, ev: _Events, source_label: str,
                       require_slides: bool, base_info: dict | None = None,
                       export_formats: list[str] | None = None, title: str = "") -> dict:
    formats = normalize_formats(export_formats)
    what = {("pdf",): "a PDF", ("pptx",): "a PowerPoint", ("pdf", "pptx"): "a PDF and a PowerPoint"}[tuple(formats)]
    video = out_dir / "video.mp4"
    ev.emit("detect", 0.0, "Looking for slides…", force=True)
    det = analyze_video(video, opts, lambda f: ev.emit("detect", f, "Looking for slides…"))
    if require_slides and not det.slides:
        raise NoSlidesFoundError()
    n = len(det.slides)
    ev.emit("export", 0.0, f"Saving {n} slide{'s' if n != 1 else ''} as images and {what}…", force=True)
    slides_dir = out_dir / "slides"
    tmp_dir = Path(tempfile.mkdtemp(prefix=".slides-", dir=out_dir))
    try:
        export_slides(
            video, det.slides, tmp_dir, ("png", "json", *formats),
            crop=opts.crop, source=source_label, video_duration=det.duration, title=title,
            extra={"options": opts.to_dict(), "motion_boxes": [list(map(lambda v: round(v, 4), b)) for b in det.motion_boxes],
                   "full_frame_spans": det.full_frame_spans, "export_formats": formats, "title": title},
            on_progress=lambda f: ev.emit("export", 0.85 * f),
        )
        # swap in atomically-ish so a re-detect never leaves a half-written folder
        old = out_dir / ".slides-old"
        if old.exists():
            shutil.rmtree(old, ignore_errors=True)
        if slides_dir.exists():
            slides_dir.rename(old)
        tmp_dir.rename(slides_dir)
        shutil.rmtree(old, ignore_errors=True)
    finally:
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
    zip_path = make_zip(slides_dir, out_dir / "slides.zip")
    manifest = json.loads((slides_dir / "slides.json").read_text(encoding="utf-8"))
    ev.emit("export", 1.0, f"Done: {n} slide{'s' if n != 1 else ''} found.", force=True)
    return _result(out_dir, manifest, base_info, zip_path)


def run(
    source: str | os.PathLike,
    out_dir: str | os.PathLike,
    headers: dict | None = None,
    slide_options: SlideOptions | dict | None = None,
    on_event: EventFn | None = None,
    skip_slides: bool = False,
    *,
    require_slides: bool = False,
    source_label: str | None = None,
    export_formats: list[str] | str | None = None,
    title: str = "",
) -> dict:
    """Run the whole pipeline. Writes ``out_dir/video.mp4``, ``out_dir/slides/…``
    and ``out_dir/slides.zip``; returns the manifest plus ``video`` and ``zip`` paths."""
    source = str(source)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    opts = _options(slide_options)
    formats = normalize_formats(export_formats)
    require_slides = require_slides or opts.require_slides
    label = source_label or redact_url(source)
    weights = WEIGHTS if not skip_slides else {
        "probe": (0.0, 0.05), "convert": (0.05, 1.0), "detect": (1.0, 1.0), "export": (1.0, 1.0)}
    ev = _Events(on_event, weights)

    # ---- probe: what is it? (by content, not by name) --------------------
    ev.emit("probe", 0.0, "Checking the recording…", force=True)
    info: PlaylistInfo | None = None
    sinfo = sniff_source(source, headers)
    if sinfo.kind == "hls":
        info = probe_playlist(source, headers)
        res = info.chosen.resolution
        bits = [fmt_time(info.duration) + " long"]
        if res:
            bits.append(f"{res[0]}×{res[1]}")
        if info.encryption == "aes-128":
            bits.append("encrypted (AES-128)")
        ev.emit("probe", 1.0, "Found a stream: " + ", ".join(bits) + ".", force=True,
                extra={"media_duration": round(info.duration, 2)})
    else:
        m = sinfo.media
        what = "a DASH stream" if sinfo.kind == "dash" else "a video"
        bits = [fmt_time(m.duration) + " long"] if m.duration else []
        if m.width:
            bits.append(f"{m.width}×{m.height}")
        ev.emit("probe", 1.0, f"Found {what}" + (": " + ", ".join(bits) if bits else "") + ".", force=True,
                extra={"media_duration": round(m.duration, 2)} if m.duration else None)

    # ---- convert -----------------------------------------------------------
    ev.emit("convert", 0.0, "Saving the video as MP4…", force=True)
    video = out_dir / "video.mp4"
    conv = convert_to_mp4(
        source, video, headers,
        lambda f: ev.emit("convert", f, "Saving the video as MP4…"),
        info=info, source_info=None if info is not None else sinfo,
    )
    convert_info = {
        "duration": round(conv.duration, 2),
        "width": conv.width,
        "height": conv.height,
        "has_audio": conv.has_audio,
        "size_bytes": conv.size_bytes,
        "warnings": list(conv.warnings),
    }
    ev.emit("convert", 1.0, "Video saved as MP4.", force=True)

    if skip_slides:
        manifest = {"source": label, "video_duration": round(conv.duration, 2), "slides": []}
        res = _result(out_dir, manifest, convert_info, None)
        res["pdf"] = None
        res["pptx"] = None
        res["export_formats"] = formats
        return res

    return _detect_and_export(out_dir, opts, ev, label, require_slides, convert_info, formats, title)


def redetect(out_dir: str | os.PathLike, slide_options: SlideOptions | dict | None = None,
             on_event: EventFn | None = None, source_label: str | None = None,
             export_formats: list[str] | str | None = None, title: str | None = None) -> dict:
    """Re-run detect + export on an existing ``out_dir/video.mp4``."""
    out_dir = Path(out_dir)
    video = out_dir / "video.mp4"
    if not video.exists():
        raise InvalidInputError("There is no converted video for this job yet.")
    opts = _options(slide_options)
    label = source_label
    old_manifest = out_dir / "slides" / "slides.json"
    old = {}
    if old_manifest.exists():
        try:
            old = json.loads(old_manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old = {}
    if label is None:
        label = old.get("source")
    formats = normalize_formats(export_formats if export_formats is not None else old.get("export_formats"))
    title = title if title is not None else (old.get("title") or "")
    vi = probe_video(video)
    info = {"duration": round(vi.duration, 2), "width": vi.width, "height": vi.height,
            "has_audio": vi.has_audio, "size_bytes": video.stat().st_size}
    ev = _Events(on_event, {"probe": (0, 0), "convert": (0, 0), "detect": (0.0, 0.75), "export": (0.75, 1.0)})
    return _detect_and_export(out_dir, opts, ev, label or str(video), opts.require_slides, info, formats, title)


def edit_slides(out_dir: str | os.PathLike, add: list[float] | None = None,
                remove: list[int] | None = None, confirm: list[int] | None = None,
                confirm_all: bool = False, title: str | None = None) -> dict:
    """Apply manual edits and re-export. Order: confirm (clear the "check"
    flag of 1-based indices, or of every slide with ``confirm_all``), then
    remove indices, then add times. All indices refer to the current list."""
    out_dir = Path(out_dir)
    video = out_dir / "video.mp4"
    slides_dir = out_dir / "slides"
    manifest_path = slides_dir / "slides.json"
    if not video.exists():
        raise InvalidInputError("There is no converted video for this job yet.")
    vi = probe_video(video)
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    else:
        manifest = {"source": str(video), "video_duration": round(vi.duration, 2), "slides": []}
    duration = float(manifest.get("video_duration") or vi.duration)
    opts = manifest.get("options") or {}
    crop = tuple(opts["crop"]) if opts.get("crop") else None
    current = [Slide.from_dict(d) for d in manifest.get("slides", [])]
    for s in current:
        s.crop = crop

    # ---- validate ----------------------------------------------------------
    remove = list(remove or [])
    add = list(add or [])
    for i in remove:
        if isinstance(i, bool) or not isinstance(i, int):
            raise InvalidInputError("Slide numbers must be whole numbers like 3 (counting from 1).")
        if not (1 <= i <= len(current)):
            raise InvalidInputError(
                f"There is no slide number {i}. Valid numbers are 1 to {len(current)}."
                if current else "There are no slides to remove."
            )
    confirm = list(confirm or [])
    for i in confirm:
        if isinstance(i, bool) or not isinstance(i, int):
            raise InvalidInputError("Slide numbers must be whole numbers like 3 (counting from 1).")
        if not (1 <= i <= len(current)):
            raise InvalidInputError(
                f"There is no slide number {i}. Valid numbers are 1 to {len(current)}."
                if current else "There are no slides to confirm."
            )
    times = []
    for t in add:
        if isinstance(t, bool):
            raise InvalidInputError("Times must be numbers of seconds.")
        try:
            tv = float(t)
        except (TypeError, ValueError):
            raise InvalidInputError("Times must be numbers of seconds.") from None
        if not (0.0 <= tv <= duration) or tv != tv:
            raise InvalidInputError(
                f"{tv:g} s is outside the video (0 to {duration:.2f} s)."
            )
        times.append(tv)

    # ---- apply -------------------------------------------------------------
    for s in current:
        if confirm_all or s.index in set(confirm):
            s.needs_check = False
    keep = [s for s in current if s.index not in set(remove)]
    old_files = {id(s): slides_dir / slide_filename(s.index) for s in keep}
    for t in times:
        keep.append(Slide(index=0, start=t, end=duration,
                          capture_time=max(0.0, min(t + 0.5, duration - 0.05)),
                          score=0.0, needs_check=False, manual=True, crop=crop))
    keep.sort(key=lambda s: (s.start, s.manual))
    stash = Path(tempfile.mkdtemp(prefix=".edit-", dir=out_dir))
    try:
        reuse: dict[int, Path] = {}
        for new_i, s in enumerate(keep, start=1):
            src = old_files.get(id(s))
            if src is not None and src.exists():
                dst = stash / f"{new_i}.png"
                shutil.copyfile(src, dst)
                reuse[new_i] = dst
            s.index = new_i
        for k, s in enumerate(keep):
            s.end = keep[k + 1].start if k + 1 < len(keep) else duration
        extra = {k: v for k, v in manifest.items() if k not in ("source", "video_duration", "slides")}
        if title is not None:
            extra["title"] = title
        formats = normalize_formats(extra.get("export_formats"))
        export_slides(video, keep, slides_dir, ("png", "json", *formats), source=manifest.get("source"),
                      video_duration=duration, extra=extra, reuse=reuse, title=extra.get("title") or "")
        if not keep:
            (slides_dir / "slides.pdf").unlink(missing_ok=True)
            (slides_dir / "slides.pptx").unlink(missing_ok=True)
    finally:
        shutil.rmtree(stash, ignore_errors=True)
    zip_path = make_zip(slides_dir, out_dir / "slides.zip")
    new_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    info = {"duration": round(vi.duration, 2), "width": vi.width, "height": vi.height,
            "has_audio": vi.has_audio, "size_bytes": video.stat().st_size}
    return _result(out_dir, new_manifest, info, zip_path)


def ensure_export(out_dir: str | os.PathLike, fmt: str, title: str | None = None) -> Path | None:
    """Make ``slides/slides.<fmt>`` (pdf / pptx) from the saved slide pictures if it isn't there
    (a job made before PowerPoint export, or a format that wasn't chosen) and add it to the ZIP.
    Returns the path, or None when there are no slides."""
    import img2pdf

    fmt = normalize_formats(fmt)[0]
    out_dir = Path(out_dir)
    slides_dir = out_dir / "slides"
    target = slides_dir / f"slides.{fmt}"
    if target.exists():
        return target
    mpath = slides_dir / "slides.json"
    if not mpath.exists():
        return None
    manifest = json.loads(mpath.read_text(encoding="utf-8"))
    slides = [Slide.from_dict(d) for d in manifest.get("slides", [])]
    images = [slides_dir / d["file"] for d in manifest.get("slides", []) if d.get("file")]
    if not slides or len(images) != len(slides) or not all(p.exists() for p in images):
        return None
    if fmt == "pdf":
        tmp = target.with_name(target.name + ".part")
        layout = img2pdf.get_fixed_dpi_layout_fun((72, 72))
        with open(tmp, "wb") as fh:
            fh.write(img2pdf.convert([str(p) for p in images], layout_fun=layout))
        os.replace(tmp, target)
    else:
        write_pptx(images, slides, target, title=title if title is not None else (manifest.get("title") or ""),
                   source=manifest.get("source") or "")
    make_zip(slides_dir, out_dir / "slides.zip")
    return target


__all__ = ["run", "redetect", "edit_slides", "ensure_export", "make_zip", "fmt_time", "WEIGHTS"]
