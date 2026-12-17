"""Save detected slides as full-resolution PNGs, a PDF, a PowerPoint (.pptx) and a JSON manifest."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable

import img2pdf

from .errors import ConversionError, InvalidInputError
from .probe import ffmpeg_bin, probe_video
from .slides import Box, Slide, crop_filter

_SLIDE_FILE_RE = re.compile(r"^slide_\d{3,}\.png$")


FORMATS = ("pdf", "pptx")            # slide document formats a person can choose
PPTX_WIDTH_EMU = 12192000             # 13.333 in: PowerPoint's own 16:9 width
JPEG_OVER_BYTES = 4 * 1024 * 1024     # PNGs larger than this go into the .pptx as JPEG (q 92)


@dataclass
class ExportResult:
    images: list[Path]
    pdf: Path | None
    manifest: Path | None
    pptx: Path | None = None


def normalize_formats(value) -> list[str]:
    """'pdf' | 'pptx' | 'both' | a list of those -> an ordered, de-duplicated list (PDF first).
    Raises InvalidInputError for anything else."""
    if value in (None, "", []):
        return ["pdf"]
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        raise InvalidInputError("'export_formats' must be \"pdf\", \"pptx\", \"both\" or a list like [\"pdf\", \"pptx\"].")
    out: list[str] = []
    for v in value:
        if not isinstance(v, str):
            raise InvalidInputError("'export_formats' must be \"pdf\", \"pptx\" or \"both\".")
        v = v.strip().lower().lstrip(".")
        v = {"ppt": "pptx", "powerpoint": "pptx"}.get(v, v)
        if v == "both":
            out += ["pdf", "pptx"]
        elif v in FORMATS:
            out.append(v)
        else:
            raise InvalidInputError(f"'{v}' isn't a slide format. Choose pdf, pptx or both.")
    return [f for f in FORMATS if f in out]


def _fmt_time(sec: float) -> str:
    sec = int(round(max(0.0, sec)))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def write_pptx(images: list[Path], slides: list[Slide], out_path: Path, title: str = "",
               source: str = "") -> Path:
    """One full-bleed picture per slide; the page has the pictures' aspect ratio (16:9 for
    16:9 video). Speaker notes: 'Slide N · mm:ss' and the recording's title."""
    from pptx import Presentation
    from pptx.util import Emu
    from PIL import Image

    prs = Presentation()
    with Image.open(images[0]) as im:
        w, h = im.size
    width = PPTX_WIDTH_EMU
    height = int(round(width * h / max(1, w)))
    prs.slide_width, prs.slide_height = Emu(width), Emu(height)
    blank = next((l for l in prs.slide_layouts if l.name.lower() == "blank"), prs.slide_layouts[6])
    tmpdir = out_path.parent / ".pptx-tmp"
    tmpdir.mkdir(exist_ok=True)
    label = title or (Path(source).stem if source else "")
    try:
        for img, s in zip(images, slides):
            pic = img
            if img.stat().st_size > JPEG_OVER_BYTES:  # keep the deck a sane size
                pic = tmpdir / (img.stem + ".jpg")
                with Image.open(img) as im:
                    im.convert("RGB").save(pic, "JPEG", quality=92, optimize=True)
            sl = prs.slides.add_slide(blank)
            for shape in list(sl.placeholders):
                shape._element.getparent().remove(shape._element)
            sl.shapes.add_picture(str(pic), 0, 0, width=prs.slide_width, height=prs.slide_height)
            notes = f"Slide {s.index} · {_fmt_time(s.start)}"
            if label:
                notes += f"\n{label}"
            sl.notes_slide.notes_text_frame.text = notes
        cp = prs.core_properties
        cp.title = title or label or "Slides"
        cp.author = "SlidePull"
        cp.last_modified_by = "SlidePull"
        cp.comments = f"Slides from {source}" if source else ""
        tmp = out_path.with_name(out_path.name + ".part")
        prs.save(str(tmp))
        os.replace(tmp, out_path)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    return out_path


def slide_filename(index: int) -> str:
    return f"slide_{index:03d}.png"


def _as_slide(s) -> Slide:
    if isinstance(s, Slide):
        return s
    if isinstance(s, dict):
        return Slide.from_dict(s)
    raise TypeError(f"expected Slide or dict, got {type(s).__name__}")


def _grab(video: str, t: float, out: Path, vf: str | None) -> bool:
    cmd = [ffmpeg_bin(), "-hide_banner", "-nostdin", "-loglevel", "error", "-y",
           "-ss", f"{max(0.0, t):.3f}", "-i", video, "-map", "0:v:0", "-frames:v", "1"]
    if vf:
        cmd += ["-vf", vf]
    cmd += ["-pix_fmt", "rgb24", "-f", "image2", "-c:v", "png", str(out)]
    try:
        subprocess.run(cmd, capture_output=True, timeout=120, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return False
    return out.exists() and out.stat().st_size > 0


def grab_frame(video: str, t: float, out: Path, crop: Box | None, size: tuple[int, int]) -> None:
    """Write the full-resolution frame at ``t`` (optionally cropped) to ``out``."""
    vf = crop_filter(crop, size[0], size[1]) if crop and size[0] and size[1] else None
    for cand in (t, t - 0.5, t - 1.5, 0.0):
        if _grab(video, cand, out, vf):
            return
    raise ConversionError(
        "We couldn't save one of the slide pictures. The video file may be damaged.",
        detail=f"no frame at t={t:.2f}s in {video}",
    )


def export_slides(
    video_path: str | os.PathLike,
    slides: Iterable[Slide | dict],
    out_dir: str | os.PathLike,
    formats: Iterable[str] = ("png", "pdf", "json"),
    *,
    title: str = "",
    crop: Box | None = None,
    source: str | None = None,
    video_duration: float | None = None,
    extra: dict | None = None,
    reuse: dict[int, Path] | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> ExportResult:
    """Export ``slides`` of ``video_path`` into ``out_dir``.

    ``crop`` overrides the crop stored on the slides. ``reuse`` maps a slide
    index to an already-rendered image (used when editing the slide list).
    """
    video_path = str(video_path)
    out_dir = Path(out_dir)
    formats = {f.lower().lstrip(".") for f in formats}
    bad = formats - {"png", "pdf", "pptx", "json"}
    if bad:
        raise InvalidInputError(f"Unknown export format(s): {', '.join(sorted(bad))}.")
    slides = [_as_slide(s) for s in slides]
    vi = probe_video(video_path)
    duration = float(video_duration if video_duration is not None else vi.duration)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Remove stale output of a previous export (re-detect / edits).
    for p in out_dir.iterdir():
        if _SLIDE_FILE_RE.match(p.name) or p.name in ("slides.pdf", "slides.pptx", "slides.json"):
            if not (reuse and p in reuse.values()):
                p.unlink()

    images: list[Path] = []
    targets = [(s, out_dir / slide_filename(s.index)) for s in slides]
    total = max(1, len(targets))
    done = [0]

    def work(item):
        s, path = item
        src = (reuse or {}).get(s.index)
        if src is not None and Path(src).exists():
            if Path(src) != path:
                shutil.copyfile(src, path)
        else:
            grab_frame(video_path, s.capture_time, path, crop if crop is not None else s.crop,
                       (vi.width, vi.height))
        done[0] += 1
        if on_progress:
            on_progress(0.9 * done[0] / total)
        return path

    if targets:
        with ThreadPoolExecutor(max_workers=min(4, os.cpu_count() or 2)) as pool:
            images = list(pool.map(work, targets))

    pdf_path = None
    if "pdf" in formats and images:
        pdf_path = out_dir / "slides.pdf"
        tmp = out_dir / "slides.pdf.part"
        layout = img2pdf.get_fixed_dpi_layout_fun((72, 72))  # 1 px = 1 pt: page = image size
        with open(tmp, "wb") as fh:
            fh.write(img2pdf.convert([str(p) for p in images], layout_fun=layout))
        os.replace(tmp, pdf_path)

    pptx_path = None
    if "pptx" in formats and images:
        pptx_path = write_pptx(images, slides, out_dir / "slides.pptx", title=title, source=source or "")

    manifest_path = None
    if "json" in formats:
        manifest = build_manifest(slides, source or video_path, duration,
                                  with_files="png" in formats, extra=extra)
        manifest_path = out_dir / "slides.json"
        tmp = out_dir / "slides.json.part"
        tmp.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        os.replace(tmp, manifest_path)

    if "png" not in formats:
        for p in images:
            p.unlink(missing_ok=True)
        images = []
    if on_progress:
        on_progress(1.0)
    return ExportResult(images=images, pdf=pdf_path, manifest=manifest_path, pptx=pptx_path)


def build_manifest(slides: list[Slide], source: str, duration: float,
                   with_files: bool = True, extra: dict | None = None) -> dict:
    manifest = {
        "source": str(source),
        "video_duration": round(float(duration), 2),
        "slides": [
            {
                "index": s.index,
                "start": round(s.start, 2),
                "end": round(s.end, 2),
                "capture_time": round(s.capture_time, 2),
                "file": slide_filename(s.index) if with_files else None,
                "score": round(float(s.score), 4),
                "needs_check": bool(s.needs_check),
                "manual": bool(s.manual),
                "full_frame": bool(getattr(s, "full_frame", False)),
                "check_reason": getattr(s, "check_reason", None) if s.needs_check else None,
            }
            for s in slides
        ],
    }
    if extra:
        for k, v in extra.items():
            manifest.setdefault(k, v)
    return manifest


__all__ = ["ExportResult", "export_slides", "build_manifest", "slide_filename", "grab_frame",
           "write_pptx", "normalize_formats", "FORMATS"]
