"""Save detected slides as full-resolution PNGs, a PDF and a JSON manifest."""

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


@dataclass
class ExportResult:
    images: list[Path]
    pdf: Path | None
    manifest: Path | None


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
    bad = formats - {"png", "pdf", "json"}
    if bad:
        raise InvalidInputError(f"Unknown export format(s): {', '.join(sorted(bad))}.")
    slides = [_as_slide(s) for s in slides]
    vi = probe_video(video_path)
    duration = float(video_duration if video_duration is not None else vi.duration)
    out_dir.mkdir(parents=True, exist_ok=True)

    # Remove stale output of a previous export (re-detect / edits).
    for p in out_dir.iterdir():
        if _SLIDE_FILE_RE.match(p.name) or p.name in ("slides.pdf", "slides.json"):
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
    return ExportResult(images=images, pdf=pdf_path, manifest=manifest_path)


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


__all__ = ["ExportResult", "export_slides", "build_manifest", "slide_filename", "grab_frame"]
