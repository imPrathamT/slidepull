"""Command line interface: ``slidepull convert | slides | run | serve``.

Exit codes: 0 ok, 2 bad input, 3 DRM, 4 access denied, 5 conversion failed,
6 no slides found (only with --require-slides), 1 anything else, 130 interrupted.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from . import __version__
from .core.errors import InvalidInputError, SlidePullError

EXIT_OK = 0
EXIT_BAD_INPUT = 2


# --------------------------------------------------------------------------- #
# Progress display
# --------------------------------------------------------------------------- #
STAGE_LABELS = {
    "probe": "Reading",
    "convert": "Converting",
    "detect": "Finding slides",
    "export": "Exporting",
}


class Progress:
    """A small progress bar on stderr (plain lines when not a terminal)."""

    def __init__(self, enabled: bool = True, stream=None):
        self.stream = stream or sys.stderr
        self.enabled = enabled
        self.tty = enabled and hasattr(self.stream, "isatty") and self.stream.isatty()
        self.last_stage = None
        self.last_pct = -100
        self.last_draw = 0.0
        self.width = 28

    def __call__(self, event: dict) -> None:
        if not self.enabled:
            return
        stage = event.get("stage", "")
        frac = float(event.get("progress", 0.0))
        pct = int(frac * 100)
        label = STAGE_LABELS.get(stage, stage)
        if self.tty:
            now = time.monotonic()
            if stage == self.last_stage and pct == self.last_pct and now - self.last_draw < 0.5:
                return
            filled = int(self.width * frac)
            bar = "#" * filled + "-" * (self.width - filled)
            msg = (event.get("message") or "")[:60]
            self.stream.write(f"\r[{bar}] {pct:3d}%  {label}: {msg}\033[K")
            self.stream.flush()
            self.last_draw = now
        else:
            if stage != self.last_stage or pct >= self.last_pct + 10 or (pct == 100 and self.last_pct != 100):
                self.stream.write(f"{pct:3d}%  {label}: {event.get('message', '')}\n")
                self.stream.flush()
            else:
                return
        self.last_stage = stage
        self.last_pct = pct

    def stage_fn(self, stage: str, message: str):
        """Adapter for single-stage operations that report a 0..1 fraction."""
        return lambda f: self({"stage": stage, "progress": f, "message": message})

    def done(self) -> None:
        if self.enabled and self.tty:
            self.stream.write("\n")
            self.stream.flush()


# --------------------------------------------------------------------------- #
# Argument helpers
# --------------------------------------------------------------------------- #
def parse_header(text: str) -> tuple[str, str]:
    name, sep, value = text.partition(":")
    if not sep or not name.strip():
        raise argparse.ArgumentTypeError(
            f"'{text}' isn't a header. Use the form \"Name: value\", e.g. -H \"Cookie: session=abc\"."
        )
    return name.strip(), value.strip()


def parse_box(text: str) -> tuple[float, float, float, float]:
    parts = [p for p in text.replace(" ", "").split(",") if p != ""]
    try:
        vals = tuple(float(p) for p in parts)
    except ValueError:
        vals = ()
    if len(vals) != 4 or not all(0 <= v <= 1 for v in vals) or vals[2] <= 0 or vals[3] <= 0:
        raise argparse.ArgumentTypeError(
            f"'{text}' isn't a region. Use x,y,w,h as fractions of the picture, e.g. 0.75,0.7,0.25,0.3."
        )
    return vals  # type: ignore[return-value]


def _add_header_flag(p: argparse.ArgumentParser) -> None:
    p.add_argument("-H", "--header", dest="headers", action="append", type=parse_header, default=[],
                   metavar='"Name: value"',
                   help="extra HTTP header for every request of this link: playlist/manifest, pieces, keys (repeatable), "
                        'e.g. -H "Cookie: session=abc"')


def _add_slide_flags(p: argparse.ArgumentParser) -> None:
    g = p.add_argument_group("slide detection")
    g.add_argument("--sensitivity", type=float, default=0.5,
                   help="0..1, higher finds more slides (default 0.5)")
    g.add_argument("--sample-fps", type=float, default=1.0, help="frames analysed per second (default 1)")
    g.add_argument("--min-stable", type=float, default=1.5,
                   help="seconds a picture must stay unchanged to count (default 1.5)")
    g.add_argument("--no-dedupe", action="store_true", help="keep slides that are shown again later")
    g.add_argument("--no-auto-mask", action="store_true",
                   help="don't auto-ignore a moving region such as a speaker webcam")
    g.add_argument("--ignore", type=parse_box, nargs="+", action="extend", default=[], metavar="x,y,w,h",
                   help="region(s) to ignore, as fractions of the picture (repeatable)")
    g.add_argument("--crop", type=parse_box, default=None, metavar="x,y,w,h",
                   help="only look at this region (where the slides are)")
    g.add_argument("--require-slides", action="store_true",
                   help="fail with exit code 6 if no slides are found")
    g.add_argument("--format", dest="export_format", choices=["pdf", "pptx", "both"], default="pdf",
                   help="save the slides as a PDF, a PowerPoint (.pptx) or both (default pdf)")


def _slide_options(args):
    from .core.slides import SlideOptions

    return SlideOptions(
        sample_fps=args.sample_fps,
        sensitivity=args.sensitivity,
        min_stable_seconds=args.min_stable,
        ignore_regions=list(args.ignore),
        auto_mask_motion=not args.no_auto_mask,
        dedupe=not args.no_dedupe,
        crop=args.crop,
        require_slides=args.require_slides,
    ).validated()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="slidepull",
        description="Turn your own webinar recording (any video link or file: HLS, DASH, MP4, MOV, WebM, MKV, AVI...) into an MP4 "
                    "and a deck of slide images + PDF.",
    )
    parser.add_argument("--version", action="version", version=f"slidepull {__version__}")
    sub = parser.add_subparsers(dest="command", metavar="COMMAND")

    p = sub.add_parser("convert", help="convert any recording (HLS/DASH link, video link or file) to .mp4")
    p.add_argument("source", metavar="SOURCE", help="https link (HLS .m3u8, DASH .mpd, or a video), or a local file in any video format")
    p.add_argument("-o", "--output", required=True, metavar="OUT.mp4", help="output .mp4 file")
    _add_header_flag(p)
    p.add_argument("-q", "--quiet", action="store_true", help="no progress bar")
    p.add_argument("--json", action="store_true", help="print the result as JSON")

    p = sub.add_parser("slides", help="extract the slides from a video file")
    p.add_argument("video", metavar="VIDEO", help="the video file (.mp4, .mov, .mkv, .webm)")
    p.add_argument("-o", "--output", required=True, metavar="OUT_DIR", help="folder for the slides")
    _add_slide_flags(p)
    p.add_argument("-q", "--quiet", action="store_true", help="no progress bar")
    p.add_argument("--json", action="store_true", help="print the result as JSON")

    p = sub.add_parser("run", help="convert, then extract the slides")
    p.add_argument("source", metavar="SOURCE", help="https link (HLS .m3u8, DASH .mpd, or a video), or a local file in any video format")
    p.add_argument("-o", "--output", required=True, metavar="OUT_DIR", help="output folder")
    _add_header_flag(p)
    _add_slide_flags(p)
    p.add_argument("--video-only", action="store_true", help="only convert, skip slide extraction")
    p.add_argument("-q", "--quiet", action="store_true", help="no progress bar")
    p.add_argument("--json", action="store_true", help="print the result as JSON")

    p = sub.add_parser("serve", help="start the local web app")
    p.add_argument("--host", default="127.0.0.1",
                   help="address to listen on (default 127.0.0.1 = this computer only; "
                        "0.0.0.0 = also phones on the same Wi-Fi, with an access key)")
    p.add_argument("--port", type=int, default=8000, help="port (default 8000)")
    p.add_argument("--data-dir", default=None,
                   help="where jobs are stored (default $SLIDEPULL_DATA_DIR or ./slidepull-data)")
    p.add_argument("--workers", type=int, default=None,
                   help="jobs processed in parallel (default $SLIDEPULL_WORKERS or 2)")
    return parser


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def _human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{n} B"


def _out_mp4(path: str) -> Path:
    out = Path(path).expanduser()
    if out.is_dir() or str(path).endswith(("/", os.sep)):
        return out / "video.mp4"
    if out.suffix.lower() != ".mp4":
        out = out.with_name(out.name + ".mp4")
    return out


def cmd_convert(args) -> int:
    from .core.convert import convert_to_mp4
    from .core.pipeline import fmt_time

    progress = Progress(not args.quiet)
    out = _out_mp4(args.output)
    res = convert_to_mp4(args.source, out, dict(args.headers),
                         progress.stage_fn("convert", "Converting to MP4…"))
    progress.done()
    if args.json:
        print(json.dumps({"path": str(res.path), "duration": res.duration, "width": res.width,
                          "height": res.height, "has_audio": res.has_audio,
                          "size_bytes": res.size_bytes, "warnings": res.warnings}, indent=2))
    else:
        audio = "with audio" if res.has_audio else "no audio"
        print(f"Saved {res.path} ({fmt_time(res.duration)}, {res.width}×{res.height}, {audio}, "
              f"{_human_size(res.size_bytes)})")
        for w in res.warnings:
            print(f"Note: {w}")
    return EXIT_OK


def cmd_slides(args) -> int:
    from .core.export import export_slides
    from .core.slides import analyze_video

    opts = _slide_options(args)
    progress = Progress(not args.quiet)
    det = analyze_video(args.video, opts, progress.stage_fn("detect", "Looking for slides…"))
    out_dir = Path(args.output).expanduser()
    n = len(det.slides)
    from .core.export import normalize_formats
    formats = normalize_formats(args.export_format)
    exp = export_slides(
        args.video, det.slides, out_dir, ("png", "json", *formats), crop=opts.crop,
        video_duration=det.duration, title=Path(args.video).stem,
        extra={"options": opts.to_dict(), "motion_boxes": [list(b) for b in det.motion_boxes],
               "full_frame_spans": det.full_frame_spans, "export_formats": formats,
               "title": Path(args.video).stem},
        on_progress=progress.stage_fn("export", f"Saving {n} slides…"),
    )
    progress.done()
    if args.json:
        manifest = json.loads(exp.manifest.read_text()) if exp.manifest else {}
        manifest.update({"pdf": str(exp.pdf) if exp.pdf else None,
                         "pptx": str(exp.pptx) if exp.pptx else None, "slides_dir": str(out_dir)})
        print(json.dumps(manifest, indent=2))
    else:
        _print_slides_summary(n, out_dir, exp.pdf, sum(s.needs_check for s in det.slides), exp.pptx)
        if det.motion_boxes:
            print("  Ignored moving areas (speaker video / animated background): "
                  + ", ".join("x=%.2f y=%.2f w=%.2f h=%.2f" % tuple(b) for b in det.motion_boxes))
    return EXIT_OK


def _print_slides_summary(n: int, out_dir: Path, pdf, to_check: int = 0, pptx=None) -> None:
    print(f"Found {n} slide{'s' if n != 1 else ''}.")
    if n:
        print(f"  Images: {out_dir}/slide_001.png … slide_{n:03d}.png")
        if pdf:
            print(f"  PDF:    {pdf}")
        if pptx:
            print(f"  PowerPoint: {pptx}")
        if to_check:
            print(f"  {to_check} slide{'s' if to_check != 1 else ''} worth a quick check "
                  "(marked needs_check in slides.json).")
    else:
        print("  No slides found. Try a higher --sensitivity, or --crop to the slide area.")
    print(f"  Details: {out_dir / 'slides.json'}")


def cmd_run(args) -> int:
    from .core.pipeline import fmt_time, run

    opts = _slide_options(args)
    progress = Progress(not args.quiet)
    res = run(args.source, args.output, dict(args.headers), opts, progress,
              skip_slides=args.video_only, require_slides=opts.require_slides,
              export_formats=args.export_format)
    progress.done()
    if args.json:
        print(json.dumps(res, indent=2, default=str))
        return EXIT_OK
    audio = "with audio" if res.get("has_audio") else "no audio"
    print(f"Video: {res['video']} ({fmt_time(res.get('duration') or 0)}, "
          f"{res.get('width')}×{res.get('height')}, {audio})")
    for w in res.get("warnings") or []:
        print(f"Note: {w}")
    if not args.video_only:
        slides = res.get("slides") or []
        _print_slides_summary(len(slides), Path(res["slides_dir"]), res.get("pdf"),
                              sum(1 for s in slides if s.get("needs_check")), res.get("pptx"))
        if res.get("zip"):
            print(f"  ZIP:    {res['zip']}")
    return EXIT_OK


def cmd_serve(args) -> int:
    import uvicorn

    from .api.app import create_app

    from .api import access

    app = create_app(data_dir=args.data_dir, workers=args.workers, listen_host=args.host)
    shown = "localhost" if args.host in ("127.0.0.1", "0.0.0.0", "::") else args.host
    print(f"SlidePull is running: open http://{shown}:{args.port} in your browser (Ctrl+C to stop).",
          file=sys.stderr)
    if access.is_local_bind(args.host):
        print("Phone access is off (only this computer can connect). "
              "Use --host 0.0.0.0 to open SlidePull from your phone on the same Wi-Fi.", file=sys.stderr)
    else:
        key = app.state.access_key.get()
        ips = access.lan_ipv4s() if args.host in ("0.0.0.0", "::") else [args.host]
        urls = access.phone_urls(args.port, key, ips)
        if urls:
            print("On your phone (same Wi-Fi), open:", file=sys.stderr)
            for u in urls:
                print(f"  {u}", file=sys.stderr)
            print("  (or scan the code under 'Use on your phone' on SlidePull's home page)", file=sys.stderr)
        else:
            print("Phone access is on, but this computer isn't on a network. Connect it to Wi-Fi.",
                  file=sys.stderr)
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return EXIT_OK


COMMANDS = {"convert": cmd_convert, "slides": cmd_slides, "run": cmd_run, "serve": cmd_serve}


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as e:  # argparse already printed a usage message
        return int(e.code) if isinstance(e.code, int) else EXIT_BAD_INPUT
    if not args.command:
        parser.print_help(sys.stderr)
        return EXIT_BAD_INPUT
    debug = bool(os.environ.get("SLIDEPULL_DEBUG"))
    try:
        return COMMANDS[args.command](args)
    except SlidePullError as e:
        sys.stderr.write("\n" if sys.stderr.isatty() else "")
        print(f"Error: {e.message}", file=sys.stderr)
        if debug and e.detail:
            print(e.detail, file=sys.stderr)
        return e.exit_code
    except KeyboardInterrupt:
        print("\nStopped.", file=sys.stderr)
        return 130
    except Exception as e:  # never show a traceback to users
        if debug:
            raise
        print("Error: something unexpected went wrong. Please try again; if it keeps happening, "
              f"run with SLIDEPULL_DEBUG=1 and send us the output. ({type(e).__name__}: {e})",
              file=sys.stderr)
        return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
