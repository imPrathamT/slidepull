"""Step 2: find the slides in a video.

How it works (all on small 320 px wide grayscale frames, never full-res):

1. ffmpeg decodes the video at ``sample_fps`` and pipes raw gray frames to us.
   Each frame is lightly blurred and spooled to a temp file (memory-mapped),
   so a 3 hour webinar costs ~600 MB of temp disk, not RAM.
2. Live-video auto-mask (webcam tiles and strips, animated backgrounds):
   temporal statistics over the whole video. Consecutive-frame diffs are
   split into *quiet* ones (typical for this video) and *loud* ones (slide
   changes, grouped into episodes). A pixel is live when it changes in
   >= 12% of quiet diffs and does so in at least half of the video's
   stretches. Live blobs grow to the border of their tile.
   Stage layouts: if the slides change inside a clear rectangle (straight
   edges in the long-term picture, >= 45% of the frame, free of live video)
   and live video sits beside it, everything outside that rectangle is
   ignored. Otherwise at most 35% of the frame is masked.
3. The frames are cut into *stable runs*: consecutive frames that do not
   differ from each other or from the first frame of the run. A run that
   lasts ``min_stable_seconds`` is a settled picture. Fades and dissolves
   only produce short unstable runs, so they never become slides.
4. Each settled picture is compared with the slide currently on screen. If
   it differs meaningfully (changed area / mean difference above thresholds
   derived from ``sensitivity``) it is a new slide - unless ``dedupe`` finds
   it is a repeat of an earlier slide (64-bit dHash + pixel diff).
   Black / near-uniform pictures are never slides.
5. Neighbours that are the same slide are merged: near-identical over the
   unmasked area, or the same slide shown full screen and inside the stage
   (layout switch at the start / end of a webinar).
"""

from __future__ import annotations

import collections
import math
import os
import subprocess
import sys
import tempfile
import threading
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Callable, Iterable

import cv2
import numpy as np

from .errors import ConversionError, InvalidInputError, NoSlidesFoundError
from .probe import ffmpeg_bin, probe_video

Box = tuple[float, float, float, float]
ProgressFn = Callable[[float], None]

ANALYSIS_WIDTH = 320
MOTION_ACTIVE_RATE = 0.12      # pixel changes in >= 12% of quiet diffs -> live video
MOTION_PERSIST = 0.5           # ... and is active in >= half of the video's stretches
LAYOUT_MATCH_AREA = 0.03       # full-screen vs staged copy of a slide: < 3% differs
SLIDE_AREA_MIN = 0.45          # a slide rectangle must cover >= 45% of the frame
MOTION_SEGMENTS = 8            # stretches the video is split into for MOTION_PERSIST
MOTION_MAX_AREA = 0.35          # never mask more than 35% of the frame
BLACK_STD = 3.0                 # luma std below this -> black / uniform frame
NEEDS_CHECK_RATIO = 1.6         # change < 1.6x the threshold -> "check this one"
BLANK_SPECK_FRACTION = 0.0015   # a picture that is flat except for < 0.15% is blank


# --------------------------------------------------------------------------- #
# Options / results
# --------------------------------------------------------------------------- #
@dataclass
class SlideOptions:
    sample_fps: float = 1.0
    sensitivity: float = 0.5
    min_stable_seconds: float = 1.5
    ignore_regions: list[Box] = field(default_factory=list)
    auto_mask_motion: bool = True
    dedupe: bool = True
    crop: Box | None = None
    require_slides: bool = False

    # ---- helpers ---------------------------------------------------------- #
    @classmethod
    def field_names(cls) -> list[str]:
        return [f.name for f in fields(cls)]

    @classmethod
    def from_dict(cls, data: dict | None) -> "SlideOptions":
        """Build validated options from a plain dict (API / JSON)."""
        data = dict(data or {})
        unknown = sorted(set(data) - set(cls.field_names()))
        if unknown:
            raise InvalidInputError(
                "Unknown option(s): %s. Valid options are: %s."
                % (", ".join(unknown), ", ".join(cls.field_names()))
            )
        return cls(**data).validated()

    def to_dict(self) -> dict:
        d = asdict(self)
        d["ignore_regions"] = [list(r) for r in self.ignore_regions]
        d["crop"] = list(self.crop) if self.crop else None
        return d

    def validated(self) -> "SlideOptions":
        """Return a normalized copy; raise InvalidInputError on bad values."""

        def num(name, value, lo, hi, lo_open=False):
            if isinstance(value, bool):
                raise InvalidInputError(f"Option '{name}' must be a number.")
            try:
                v = float(value)
            except (TypeError, ValueError):
                raise InvalidInputError(f"Option '{name}' must be a number.") from None
            if math.isnan(v) or v < lo or v > hi or (lo_open and v <= lo):
                raise InvalidInputError(
                    f"Option '{name}' must be between {lo:g} and {hi:g} (got {value})."
                )
            return v

        def flag(name, value):
            if isinstance(value, bool):
                return value
            if isinstance(value, (int, float)) and value in (0, 1):
                return bool(value)
            if isinstance(value, str) and value.lower() in ("true", "false", "1", "0", "yes", "no"):
                return value.lower() in ("true", "1", "yes")
            raise InvalidInputError(f"Option '{name}' must be true or false.")

        def box(name, value) -> Box:
            if isinstance(value, str):
                value = [p for p in value.replace(" ", "").split(",") if p != ""]
            try:
                vals = [float(v) for v in value]
            except (TypeError, ValueError):
                raise InvalidInputError(
                    f"'{name}' must be four numbers x,y,w,h between 0 and 1."
                ) from None
            if len(vals) != 4 or any(math.isnan(v) for v in vals):
                raise InvalidInputError(f"'{name}' must be four numbers x,y,w,h between 0 and 1.")
            x, y, w, h = vals
            if not (0 <= x < 1 and 0 <= y < 1 and 0 < w <= 1 and 0 < h <= 1):
                raise InvalidInputError(
                    f"'{name}' must be four numbers x,y,w,h between 0 and 1 (with w,h > 0)."
                )
            w = min(w, 1 - x)
            h = min(h, 1 - y)
            return (x, y, w, h)

        regions = self.ignore_regions or []
        if isinstance(regions, (str, bytes)) or not isinstance(regions, Iterable):
            raise InvalidInputError("'ignore_regions' must be a list of x,y,w,h boxes.")
        regions = list(regions)
        if regions and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in regions) and len(regions) == 4:
            regions = [regions]  # a single box given flat
        return SlideOptions(
            sample_fps=num("sample_fps", self.sample_fps, 0, 30, lo_open=True),
            sensitivity=num("sensitivity", self.sensitivity, 0, 1),
            min_stable_seconds=num("min_stable_seconds", self.min_stable_seconds, 0, 600),
            ignore_regions=[box("ignore_regions", r) for r in regions],
            auto_mask_motion=flag("auto_mask_motion", self.auto_mask_motion),
            dedupe=flag("dedupe", self.dedupe),
            crop=box("crop", self.crop) if self.crop not in (None, "", []) else None,
            require_slides=flag("require_slides", self.require_slides),
        )


@dataclass
class Slide:
    index: int
    start: float
    end: float
    capture_time: float
    score: float
    #: The detector is unsure (change just above threshold, or picture only
    #: briefly stable): a person should check this one.
    needs_check: bool = False
    #: Added by a person in the review screen.
    manual: bool = False
    #: Captured while the slide filled the whole frame (stage layouts: the
    #: ignored areas around the slide don't apply to this picture).
    full_frame: bool = False
    #: Why ``needs_check``: "brief" (on screen only for a moment), "similar" (only a small
    #: change from the slide before), or None.
    check_reason: str | None = None
    #: The crop the slide was detected with (used by export). Not part of equality.
    crop: Box | None = field(default=None, compare=False, repr=False)

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "start": round(self.start, 2),
            "end": round(self.end, 2),
            "capture_time": round(self.capture_time, 2),
            "score": round(self.score, 4),
            "needs_check": bool(self.needs_check),
            "manual": bool(self.manual),
            "full_frame": bool(self.full_frame),
            "check_reason": self.check_reason if self.needs_check else None,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Slide":
        crop = d.get("crop")
        return cls(
            index=int(d.get("index", 0)),
            start=float(d.get("start", 0.0)),
            end=float(d.get("end", 0.0)),
            capture_time=float(d.get("capture_time", d.get("start", 0.0))),
            score=float(d.get("score", 0.0) or 0.0),
            needs_check=bool(d.get("needs_check", False)),
            manual=bool(d.get("manual", False)),
            full_frame=bool(d.get("full_frame", False)),
            check_reason=d.get("check_reason") if d.get("check_reason") in ("brief", "similar") else None,
            crop=tuple(crop) if crop else None,
        )


@dataclass
class DetectionResult:
    slides: list[Slide]
    duration: float
    #: Boxes (normalized x,y,w,h of the analysed picture) that were auto-masked.
    motion_boxes: list[Box] = field(default_factory=list)
    frames_analysed: int = 0
    #: Stage layouts: [start, end] seconds where the slide filled the whole
    #: frame (the ignored areas don't apply there; the UI hides the masks).
    full_frame_spans: list[tuple[float, float]] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# Thresholds
# --------------------------------------------------------------------------- #
@dataclass
class _Thresholds:
    change_pix: float   # per-pixel diff that counts as "changed" for slide changes
    stable_pix: float   # stricter per-pixel diff used for stability
    area: float         # changed-area fraction threshold
    mean: float         # mean-abs-diff threshold (0..1)


def _thresholds(sensitivity: float, noise: float) -> _Thresholds:
    s = min(max(sensitivity, 0.0), 1.0)
    # 0.0 -> 2% of the picture, 0.5 -> 0.65%, 1.0 -> 0.2%
    area = 0.0065 * (10.0 ** (-(s - 0.5)))
    # 0.0 -> ~7 levels, 0.5 -> ~3.5 levels, 1.0 -> ~1.6 levels (of 255)
    mean = (3.5 / 255.0) * (4.5 ** (-(s - 0.5) * 1.0))
    change_pix = max(18.0, 3.0 * noise)
    stable_pix = max(9.0, 2.0 * noise)
    return _Thresholds(change_pix=change_pix, stable_pix=stable_pix, area=area, mean=mean)


# --------------------------------------------------------------------------- #
# Frame comparison
# --------------------------------------------------------------------------- #
_K_CLOSE = cv2.getStructuringElement(cv2.MORPH_RECT, (7, 5))
_K_OPEN = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))


class _Comparer:
    def __init__(self, valid: np.ndarray, th: _Thresholds):
        self.valid_u8 = valid.astype(np.uint8) * 255
        self.n_valid = max(1, int(np.count_nonzero(valid)))
        self.th = th

    def measure(self, a: np.ndarray, b: np.ndarray, pix: float) -> tuple[float, float]:
        """(changed-area fraction, mean abs diff 0..1) over the valid region."""
        d = cv2.absdiff(a, b)
        _, ch = cv2.threshold(d, pix, 255, cv2.THRESH_BINARY)
        ch = cv2.bitwise_and(ch, self.valid_u8)
        if cv2.countNonZero(ch):
            ch = cv2.morphologyEx(ch, cv2.MORPH_CLOSE, _K_CLOSE)
            ch = cv2.morphologyEx(ch, cv2.MORPH_OPEN, _K_OPEN)
            ch = cv2.bitwise_and(ch, self.valid_u8)
            area = cv2.countNonZero(ch) / self.n_valid
        else:
            area = 0.0
        mean = cv2.mean(d, mask=self.valid_u8)[0] / 255.0
        return area, mean

    def different(self, a, b) -> tuple[bool, float]:
        changed, score, _ = self.compare(a, b)
        return changed, score

    def compare(self, a, b) -> tuple[bool, float, float]:
        """(is_different, score 0..1, how many times above the threshold)."""
        area, mean = self.measure(a, b, self.th.change_pix)
        score = min(1.0, max(area, mean * 4.0))
        ratio = max(area / self.th.area, mean / self.th.mean)
        return ratio > 1.0, score, ratio

    def stable(self, a, b) -> bool:
        area, mean = self.measure(a, b, self.th.stable_pix)
        return area <= self.th.area and mean <= self.th.mean

    def uniform(self, a) -> bool:
        """Black / blank picture: luma std < 3, or all but a speck (< 0.15%) is flat
        (e.g. a black screen with only a mouse cursor on it)."""
        _, std = cv2.meanStdDev(a, mask=self.valid_u8)
        if float(std[0][0]) < BLACK_STD:
            return True
        vals = a[self.valid_u8 > 0].astype(np.int16)
        if not vals.size:
            return True
        med = int(np.median(vals))
        return np.count_nonzero(np.abs(vals - med) > 10) / vals.size < BLANK_SPECK_FRACTION


def _run_picture(frames: np.ndarray, rs: int, re_: int, samples: int = 9) -> np.ndarray:
    """Per-pixel median of (up to ``samples``) frames of a stable run: removes a
    moving cursor or a blinking caret from the picture we judge the run by."""
    if re_ - rs < 2:
        return np.asarray(frames[(rs + re_) // 2])
    idx = np.unique(np.linspace(rs, re_, num=min(samples, re_ - rs + 1)).round().astype(int))
    stack = np.stack([np.asarray(frames[i]) for i in idx])
    return np.median(stack, axis=0).astype(np.uint8)


def _same_slide_rescaled(full: np.ndarray, staged: np.ndarray, rect: tuple[int, int, int, int]) -> bool:
    """Is ``staged``'s slide rectangle the full-frame picture ``full`` scaled
    down into it? (Layout switch: slide full screen <-> slide beside a webcam.)
    The rectangle is refined a few pixels per side, so a slightly-off estimate
    or resampling blur do not matter."""
    H, W = staged.shape[:2]
    small = cv2.resize(np.asarray(full), (W // 2, H // 2), interpolation=cv2.INTER_AREA)
    if float(small.std()) < BLACK_STD:
        return False
    b_full = cv2.GaussianBlur(np.asarray(staged), (5, 5), 0)

    def cost(r):
        x0, y0, x1, y1 = r
        if x0 < 0 or y0 < 0 or x1 > W or y1 > H or x1 - x0 < 16 or y1 - y0 < 16:
            return (2.0, 1.0)
        a = cv2.GaussianBlur(cv2.resize(np.asarray(full), (x1 - x0, y1 - y0), interpolation=cv2.INTER_AREA),
                             (5, 5), 0)[2:-2, 2:-2]
        d = cv2.absdiff(a, b_full[y0:y1, x0:x1][2:-2, 2:-2])
        return (np.count_nonzero(d > 24) / d.size, float(d.mean()) / 255.0)

    r = list(rect)
    best = cost(r)
    for _ in range(12):
        improved = False
        for i in range(4):
            for step in (-1, 1):
                t = list(r)
                t[i] += step
                c = cost(t)
                if c < best:
                    best, r, improved = c, t, True
        if not improved:
            break
    return best[0] < LAYOUT_MATCH_AREA and best[1] < 0.02


def _dhash(frame: np.ndarray, valid: np.ndarray) -> int:
    img = frame
    if not valid.all():
        img = frame.copy()
        img[~valid] = int(np.median(frame[valid])) if valid.any() else 0
    small = cv2.resize(img, (9, 8), interpolation=cv2.INTER_AREA).astype(np.int16)
    bits = (small[:, 1:] > small[:, :-1]).flatten()
    value = 0
    for b in bits:
        value = (value << 1) | int(b)
    return value


def _hamming(a: int, b: int) -> int:
    return (a ^ b).bit_count()


# --------------------------------------------------------------------------- #
# Decoding
# --------------------------------------------------------------------------- #
def _crop_px(crop: Box | None, w0: int, h0: int) -> tuple[int, int, int, int] | None:
    if not crop:
        return None
    x, y, w, h = crop
    cx = int(round(x * w0))
    cy = int(round(y * h0))
    cw = int(round(w * w0))
    ch = int(round(h * h0))
    cx = min(max(cx, 0), max(w0 - 16, 0))
    cy = min(max(cy, 0), max(h0 - 16, 0))
    cw = max(16, min(cw, w0 - cx))
    ch = max(16, min(ch, h0 - cy))
    return cx, cy, cw, ch


def crop_filter(crop: Box | None, w0: int, h0: int) -> str | None:
    px = _crop_px(crop, w0, h0)
    if px is None:
        return None
    cx, cy, cw, ch = px
    return f"crop={cw}:{ch}:{cx}:{cy}"


def _read_exact(stream, view: memoryview) -> int:
    got = 0
    n = len(view)
    while got < n:
        r = stream.readinto(view[got:])
        if not r:
            break
        got += r
    return got


def _decode_frames(
    video_path: str,
    fps: float,
    crop: Box | None,
    w0: int,
    h0: int,
    duration: float,
    spool_path: str,
    on_progress: Callable[[float], None] | None,
) -> tuple[int, int, int]:
    """Decode sampled gray frames into ``spool_path``. Returns (n, height, width)."""
    px = _crop_px(crop, w0, h0)
    sw, sh = (px[2], px[3]) if px else (w0, h0)
    aw = ANALYSIS_WIDTH
    ah = max(2, int(round(aw * sh / max(sw, 1) / 2.0)) * 2)
    vf = [f"fps={fps:g}"]
    cf = crop_filter(crop, w0, h0)
    if cf:
        vf.append(cf)
    vf += [f"scale={aw}:{ah}:flags=area", "format=gray"]
    cmd = [
        ffmpeg_bin(), "-hide_banner", "-nostdin", "-loglevel", "error",
        "-skip_loop_filter", "all", "-threads", "0",
        "-i", str(video_path),
        "-an", "-sn", "-dn", "-map", "0:v:0",
        "-vf", ",".join(vf),
        "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
    ]
    frame_bytes = aw * ah
    expected = max(1, int(duration * fps) + 1) if duration > 0 else 0
    tail: collections.deque[str] = collections.deque(maxlen=50)
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
        bufsize=frame_bytes * 4,
    )

    def _drain():
        assert proc.stderr is not None
        for line in proc.stderr:
            tail.append(line.decode("utf-8", "replace").rstrip())

    t = threading.Thread(target=_drain, daemon=True)
    t.start()
    n = 0
    buf = bytearray(frame_bytes)
    view = memoryview(buf)
    last_report = -1.0
    try:
        with open(spool_path, "wb") as fh:
            assert proc.stdout is not None
            while True:
                got = _read_exact(proc.stdout, view)
                if got < frame_bytes:
                    break
                frame = np.frombuffer(buf, dtype=np.uint8).reshape(ah, aw)
                blurred = cv2.GaussianBlur(frame, (3, 3), 0)
                fh.write(blurred.tobytes())
                n += 1
                if on_progress and expected:
                    frac = min(n / expected, 1.0)
                    if frac - last_report >= 0.005:
                        last_report = frac
                        on_progress(frac)
        proc.wait()
    except BaseException:
        proc.kill()
        proc.wait()
        raise
    finally:
        t.join(timeout=5)
    if n == 0:
        raise InvalidInputError(
            "We couldn't read any pictures from this video. It may be damaged or audio-only.",
            detail="\n".join(tail),
        )
    return n, ah, aw


# --------------------------------------------------------------------------- #
# Masks
# --------------------------------------------------------------------------- #
def _region_mask(regions: list[Box], crop: Box | None, h: int, w: int) -> np.ndarray:
    """True = ignored. ``regions`` are normalized to the full video frame."""
    mask = np.zeros((h, w), dtype=bool)
    for (rx, ry, rw, rh) in regions:
        if crop:
            cx, cy, cw, ch = crop
            rx, ry, rw, rh = (rx - cx) / cw, (ry - cy) / ch, rw / cw, rh / ch
        x0 = int(math.floor(max(rx, 0.0) * w))
        y0 = int(math.floor(max(ry, 0.0) * h))
        x1 = int(math.ceil(min(rx + rw, 1.0) * w))
        y1 = int(math.ceil(min(ry + rh, 1.0) * h))
        if x1 > x0 and y1 > y0:
            mask[y0:y1, x0:x1] = True
    return mask


def _iter_diffs(frames: np.ndarray, chunk: int = 48):
    """Yield (start_index, abs diffs of consecutive frames) in chunks."""
    n = len(frames)
    for s in range(0, n - 1, chunk):
        e = min(n - 1, s + chunk)
        block = np.asarray(frames[s:e + 1], dtype=np.int16)
        yield s, np.abs(np.diff(block, axis=0)).astype(np.uint8)


def _snap_to_tile(x0: int, y0: int, x1: int, y1: int, edges_x: np.ndarray | None,
                  edges_y: np.ndarray | None, h: int, w: int) -> tuple[int, int, int, int]:
    """Grow a motion box outwards to the border of the tile it sits in.

    The person in a webcam tile moves, the wall behind them doesn't, so the
    moving pixels are only part of the tile. The tile's border is a straight
    edge in the long-term (median) picture: look for the strongest one a bit
    outside each side. Without a clear edge, grow by 25% of the box size.
    """
    bw, bh = x1 - x0, y1 - y0
    sx, sy = max(4, int(0.35 * bw)), max(4, int(0.35 * bh))
    gx, gy = max(3, int(0.25 * bw)), max(3, int(0.25 * bh))
    strong = 18.0  # mean Sobel response along the side (~ a 5-level step per px)

    def pick(profile: np.ndarray, positions: range, default: int, border: int, border_reach: bool) -> int:
        if len(positions) and profile.size:
            k = int(np.argmax(profile))
            if profile[k] >= strong:
                return positions[k]
        return border if border_reach else default

    if edges_x is not None:
        cols = range(max(0, x0 - sx), min(x1, x0 + 7))
        prof = edges_x[y0:y1, cols.start:cols.stop].mean(axis=0) if len(cols) else np.array([])
        nx0 = pick(prof, cols, max(0, x0 - gx), 0, x0 - sx <= 2)
        cols = range(max(x0, x1 - 7), min(w, x1 + sx))
        prof = edges_x[y0:y1, cols.start:cols.stop].mean(axis=0) if len(cols) else np.array([])
        nx1 = pick(prof, cols, min(w, x1 + gx), w, x1 + sx >= w - 2) + 1
        rows = range(max(0, y0 - sy), min(y1, y0 + 7))
        prof = edges_y[rows.start:rows.stop, nx0:nx1].mean(axis=1) if len(rows) else np.array([])
        ny0 = pick(prof, rows, max(0, y0 - gy), 0, y0 - sy <= 2)
        rows = range(max(y0, y1 - 7), min(h, y1 + sy))
        prof = edges_y[rows.start:rows.stop, nx0:nx1].mean(axis=1) if len(rows) else np.array([])
        ny1 = pick(prof, rows, min(h, y1 + gy), h, y1 + sy >= h - 2) + 1
    else:
        nx0, ny0, nx1, ny1 = max(0, x0 - gx), max(0, y0 - gy), min(w, x1 + gx), min(h, y1 + gy)
    pad = 2
    return max(0, nx0 - pad), max(0, ny0 - pad), min(w, nx1 + pad), min(h, ny1 + pad)


def _boxes_from(cand: np.ndarray, valid_area: int, budget: float,
                ref: np.ndarray | None = None) -> tuple[np.ndarray, list[tuple[int, int, int, int]]]:
    h, w = cand.shape
    m = cand.astype(np.uint8)
    m = cv2.morphologyEx(m, cv2.MORPH_OPEN, cv2.getStructuringElement(cv2.MORPH_RECT, (2, 2)))
    m = cv2.dilate(m, cv2.getStructuringElement(cv2.MORPH_RECT, (9, 9)))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(m, connectivity=8)
    comps = []
    min_px = max(8, int(0.001 * h * w))
    for i in range(1, n):
        x, y, bw, bh, _area = stats[i]
        active = int(np.count_nonzero(cand[y:y + bh, x:x + bw] & (labels[y:y + bh, x:x + bw] == i)))
        if active < min_px:
            continue
        comps.append((active, x, y, bw, bh))
    comps.sort(reverse=True)
    mask = np.zeros((h, w), dtype=bool)
    boxes = []
    limit = budget * h * w
    edges_x = edges_y = None
    if ref is not None:
        edges_x = np.abs(cv2.Sobel(ref, cv2.CV_32F, 1, 0, ksize=3))
        edges_y = np.abs(cv2.Sobel(ref, cv2.CV_32F, 0, 1, ksize=3))
    for active, x, y, bw, bh in comps:
        # Grow the box to the whole tile; fall back to a small pad if that
        # would break the area budget.
        grown = _extend_to_edges(_snap_to_tile(x, y, x + bw, y + bh, edges_x, edges_y, h, w), h, w)
        small = (max(0, x - 3), max(0, y - 3), min(w, x + bw + 3), min(h, y + bh + 3))
        for x0, y0, x1, y1 in (grown, small):
            trial = mask.copy()
            trial[y0:y1, x0:x1] = True
            if np.count_nonzero(trial) <= limit:
                mask = trial
                boxes.append((x0, y0, x1 - x0, y1 - y0))
                break
    return mask, boxes


def _diff_stats(frames: np.ndarray, valid: np.ndarray, thr: float, segments: int,
                judge: np.ndarray | None = None):
    """One pass over consecutive-frame diffs.

    Returns (per-diff changed fraction over ``valid``, per-segment per-pixel
    active counts for *quiet* diffs, quiet diffs per segment). A diff is quiet
    when it changes little more than a typical diff of this video: slide
    transitions are loud and rare, a webcam or an animated background changes a
    similar amount in every diff, so quiet diffs show what moves *all the time*.
    ``judge``: the pixels loudness is judged on (default ``valid``); once live
    regions are known they are left out, so an animated background covering
    40% of the frame cannot drown out the slide changes.
    """
    n = len(frames)
    h, w = valid.shape
    if judge is None:
        judge = valid
    n_valid = max(1, int(judge.sum()))
    fracs = np.empty(n - 1, dtype=np.float64)
    for s, d in _iter_diffs(frames):
        act = (d > thr) & judge
        fracs[s:s + len(d)] = act.reshape(len(d), -1).sum(axis=1) / n_valid
    med = float(np.median(fracs))
    quiet = fracs <= 1.5 * med + 0.01
    seg_of = np.minimum((np.arange(n - 1) * segments) // max(1, n - 1), segments - 1)
    counts = np.zeros((segments, h, w), dtype=np.uint32)
    qn = np.zeros(segments, dtype=np.int64)
    # Loud diffs are grouped into *episodes* (a run of consecutive loud diffs:
    # one cut, one fade, or one intro video). ``loud_counts`` counts in how
    # many episodes each pixel changed, so a 20 s animated intro weighs as
    # much as one slide change.
    loud_counts = np.zeros((h, w), dtype=np.uint32)
    episode = np.zeros((h, w), dtype=bool)
    n_episodes = 0
    in_episode = False
    for s, d in _iter_diffs(frames):
        q = quiet[s:s + len(d)]
        act = d > thr
        for k in range(len(d)):
            if not q[k]:
                episode |= act[k]
                in_episode = True
            elif in_episode:
                loud_counts += episode
                episode[:] = False
                n_episodes += 1
                in_episode = False
        if not q.any():
            continue
        sg = seg_of[s:s + len(d)]
        for k in np.unique(sg[q]):
            m = q & (sg == k)
            counts[k] += act[m].sum(axis=0, dtype=np.uint32)
            qn[k] += int(m.sum())
    if in_episode:
        loud_counts += episode
        n_episodes += 1
    return fracs, counts, qn, loud_counts, n_episodes


def _extend_to_edges(box: tuple[int, int, int, int], h: int, w: int, reach: float = 0.06):
    """A box that nearly touches a frame edge is a side strip / bottom bar:
    extend it to that edge (the sliver between would only be a border)."""
    x0, y0, x1, y1 = box
    if x0 <= reach * w:
        x0 = 0
    if y0 <= reach * h:
        y0 = 0
    if x1 >= (1 - reach) * w:
        x1 = w
    if y1 >= (1 - reach) * h:
        y1 = h
    return x0, y0, x1, y1


def _motion_mask(frames: np.ndarray, valid: np.ndarray, thr: float = 8.0) -> tuple[np.ndarray, list[tuple[int, int, int, int]], tuple[int, int, int, int] | None]:
    """Mask of persistently live / animated regions (webcam tiles and strips,
    animated backgrounds, tickers). True = ignored.

    Temporal statistics over the whole video: for every pixel, how often it
    changes in *quiet* diffs (see ``_diff_stats``), measured separately in
    ``MOTION_SEGMENTS`` stretches of the video. A pixel is live when it changes
    in >= ``MOTION_ACTIVE_RATE`` of quiet diffs overall and is active in at
    least ``MOTION_PERSIST`` of the stretches (a video clip inside one slide
    is not live for most of the talk). Live pixels are grouped into blobs, each
    blob grows to the border of the panel it sits in (a straight edge in the
    long-term picture), and boxes that nearly touch a frame edge are extended
    to it (side strips, bottom bars). Never more than 35% of the frame.
    """
    n = len(frames)
    h, w = valid.shape
    empty = np.zeros((h, w), dtype=bool)
    if n < 6:
        return empty, [], None
    segments = int(min(MOTION_SEGMENTS, max(2, (n - 1) // 4)))

    def live(counts, qn):
        if qn.sum() < 5:
            return None
        used = qn > 0
        rate = counts[used].sum(axis=0) / float(qn[used].sum())
        seg_rate = counts[used] / qn[used][:, None, None].astype(np.float64)
        persist = (seg_rate >= MOTION_ACTIVE_RATE / 3.0).mean(axis=0)
        c = (rate >= MOTION_ACTIVE_RATE) & (persist >= MOTION_PERSIST) & valid
        return c if c.any() else None

    _f, counts, qn, loud_counts, n_loud = _diff_stats(frames, valid, thr, segments)
    cand = live(counts, qn)
    if cand is None:
        return empty, [], None
    # Second pass: judge "quiet" vs "loud" only on pixels that are not live.
    live_zone = cv2.dilate(cand.astype(np.uint8), cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))) > 0
    judge = valid & ~live_zone
    if judge.sum() >= 0.2 * valid.sum():
        _f, counts, qn, loud_counts, n_loud = _diff_stats(frames, valid, thr, segments, judge)
        cand = live(counts, qn)
        if cand is None:
            return empty, [], None
        live_zone = cv2.dilate(cand.astype(np.uint8), cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))) > 0
    idx = np.unique(np.linspace(0, n - 1, num=min(n, 41)).round().astype(int))
    ref = np.median(np.stack([np.asarray(frames[i]) for i in idx]), axis=0).astype(np.uint8)
    mask, boxes = _boxes_from(cand, int(valid.sum()), MOTION_MAX_AREA, ref)
    big = _drop_specks(cand)
    if n_loud >= 3 and big.any():
        # live video blocks the slide rectangle: the live pixels themselves plus
        # the whole tiles they were grown to
        blocked = (cv2.dilate(big.astype(np.uint8), cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5))) > 0) | mask
        content = _slide_rect(loud_counts, n_loud, blocked, valid, ref)
        if content is not None:
            framed = _outside_slide_area(cand, content, valid, ref)
            if framed is not None:
                return framed
    else:
        content = None
    if boxes and content is None and n_loud >= 3:
        content = _content_box_simple(loud_counts, n_loud, valid & ~mask)
    if boxes and content is not None:
        mask, boxes = _side_panels(boxes, content, h, w, MOTION_MAX_AREA)
    return mask, boxes, None


def _dbg(*a):
    if os.environ.get("SLIDEPULL_DEBUG_DETECT"):
        print("[detect]", *a, file=sys.stderr)


def _drop_specks(cand: np.ndarray) -> np.ndarray:
    """Live pixels in blobs of a meaningful size (>= 0.1% of the frame)."""
    h, w = cand.shape
    m = cv2.dilate(cand.astype(np.uint8), cv2.getStructuringElement(cv2.MORPH_RECT, (5, 5)))
    n, labels, stats, _ = cv2.connectedComponentsWithStats(m, connectivity=8)
    keep = np.zeros(n, dtype=bool)
    for i in range(1, n):
        if stats[i, cv2.CC_STAT_AREA] >= max(8, 0.001 * h * w):
            keep[i] = True
    return cand & keep[labels]


def _content_box_simple(loud_counts: np.ndarray, n_loud: int, region: np.ndarray):
    """Bounding box of where slides change (robust percentiles), or None."""
    need = max(2, int(math.ceil(0.08 * n_loud)))
    hot = (loud_counts >= need) & region
    if np.count_nonzero(hot) < 0.02 * hot.size:
        return None
    ys, xs = np.nonzero(hot)
    x0, x1 = (int(v) for v in np.percentile(xs, [1, 99]))
    y0, y1 = (int(v) for v in np.percentile(ys, [1, 99]))
    return x0, y0, x1 + 1, y1 + 1


def _largest_free_rect(blocked: np.ndarray) -> tuple[int, int, int, int]:
    """Largest axis-aligned rectangle (x0, y0, x1, y1) with no blocked pixel."""
    h, w = blocked.shape
    heights = np.zeros(w, dtype=np.int64)
    best = (0, 0, 0, 0, 0)
    for y in range(h):
        heights = np.where(blocked[y], 0, heights + 1)
        hs = heights.tolist() + [0]
        stack: list[int] = []
        for x in range(w + 1):
            hx = hs[x]
            while stack and hs[stack[-1]] >= hx:
                top = stack.pop()
                left = stack[-1] + 1 if stack else 0
                area = hs[top] * (x - left)
                if area > best[0]:
                    best = (area, left, y - hs[top] + 1, x, y + 1)
            stack.append(x)
    _, x0, y0, x1, y1 = best
    return x0, y0, x1, y1


def _edge_supported(ref: np.ndarray, rect: tuple[int, int, int, int]) -> bool:
    """Every side of ``rect`` that is not at the frame border must be a clear
    straight edge in the long-term picture (the border of a slide sitting in
    a stage layout), along most of its length."""
    h, w = ref.shape
    x0, y0, x1, y1 = rect
    r = ref.astype(np.int16)

    def strong(a: np.ndarray, b: np.ndarray) -> float:
        return float(np.mean(np.abs(a - b) >= 10)) if a.size else 0.0

    checks = []
    if x0 >= 3:
        checks.append(max(strong(r[y0:y1, x0 + k], r[y0:y1, x0 - 2 + k]) for k in (-1, 0, 1)))
    if x1 <= w - 3:
        checks.append(max(strong(r[y0:y1, x1 - 1 + k], r[y0:y1, x1 + 1 + k]) for k in (-1, 0, 1)))
    if y0 >= 3:
        checks.append(max(strong(r[y0 + k, x0:x1], r[y0 - 2 + k, x0:x1]) for k in (-1, 0, 1)))
    if y1 <= h - 3:
        checks.append(max(strong(r[y1 - 1 + k, x0:x1], r[y1 + 1 + k, x0:x1]) for k in (-1, 0, 1)))
    return bool(checks) and min(checks) >= 0.6


def _slide_rect(loud_counts: np.ndarray, n_loud: int, live: np.ndarray, valid: np.ndarray,
                ref: np.ndarray):
    """Rectangle (x0, y0, x1, y1) the slides live in, for stage layouts.

    = where slides change (pixels that change in a fair share of the loud
    episodes; a layout switch or an intro that happens once does not count)
    intersected with the largest rectangle free of live video, with every
    inner side on a clear straight edge of the long-term picture. None if
    there is no such rectangle (slides fill the frame)."""
    h, w = live.shape
    need = max(2, int(math.ceil(0.08 * n_loud)))
    hot = (loud_counts >= need) & valid & ~live
    if np.count_nonzero(hot) < 0.02 * hot.size:
        return None
    ys, xs = np.nonzero(hot)
    hx0, hx1 = (int(v) for v in np.percentile(xs, [0.5, 99.5]))
    hy0, hy1 = (int(v) + 1 for v in np.percentile(ys, [0.5, 99.5]))
    hx0, hy0 = hx0 - 1, hy0 - 1
    fx0, fy0, fx1, fy1 = _largest_free_rect(live | ~valid)
    if (fx1 - fx0) * (fy1 - fy0) < SLIDE_AREA_MIN * h * w:
        return None
    gx = np.abs(np.diff(ref.astype(np.int16), axis=1))   # edge between column c-1 and c -> gx[:, c-1]
    gy = np.abs(np.diff(ref.astype(np.int16), axis=0))

    def best_edge(free_side, hot_side, score, border, limit_lo, limit_hi):
        """The slide's border between the free rectangle's side and where the
        slides change: the strongest straight edge there (a slide border runs
        along the whole side; lines inside the slide are weaker), the middle
        of it when it is a few pixels wide (blur). The frame border counts
        only when there is no clear edge."""
        lo = max(limit_lo, min(free_side, hot_side) - 3)
        hi = min(limit_hi, max(free_side, hot_side) + 3)
        scored = [(c, score(c)) for c in range(lo, hi + 1) if c != border]
        top = max((sc for _, sc in scored), default=0.0)
        if top >= 0.6:
            best = [c for c, sc in scored if sc >= top - 0.02]
            # the run of best positions nearest the hot side, its middle
            target = min(max(hot_side, lo), hi)
            near = min(best, key=lambda c: abs(c - target))
            run = [near]
            while run[-1] + 1 in best:
                run.append(run[-1] + 1)
            while run[0] - 1 in best:
                run.insert(0, run[0] - 1)
            return run[len(run) // 2]
        return border if lo <= border <= hi else None

    sx = lambda c, ya, yb: float(np.mean(gx[ya:yb, c - 1] >= 10)) if 1 <= c <= w - 1 else 0.0  # noqa: E731
    sy = lambda c, xa, xb: float(np.mean(gy[c - 1, xa:xb] >= 10)) if 1 <= c <= h - 1 else 0.0  # noqa: E731
    # sides of the free rectangle, pulled in to where the slides change, on an edge
    ya, yb = max(fy0, hy0), min(fy1, hy1)
    x0 = best_edge(fx0, max(fx0, hx0), lambda c: sx(c, ya, yb), 0, max(0, fx0 - 6), fx1)
    x1 = best_edge(fx1, min(fx1, hx1), lambda c: sx(c, ya, yb), w, fx0, min(w, fx1 + 6))
    if x0 is None or x1 is None or x1 - x0 < 16:
        _dbg("slide_rect x", fx0, fx1, hx0, hx1, x0, x1)
        return None
    y0 = best_edge(fy0, max(fy0, hy0), lambda c: sy(c, x0, x1), 0, max(0, fy0 - 6), fy1)
    y1 = best_edge(fy1, min(fy1, hy1), lambda c: sy(c, x0, x1), h, fy0, min(h, fy1 + 6))
    if y0 is None or y1 is None or y1 - y0 < 16:
        _dbg("slide_rect y", fy0, fy1, hy0, hy1, y0, y1)
        return None
    inside = np.count_nonzero(hot[y0:y1, x0:x1])
    if inside < 0.8 * np.count_nonzero(hot):
        _dbg("slide_rect hot outside", inside, np.count_nonzero(hot))
        return None
    if (x1 - x0) * (y1 - y0) < SLIDE_AREA_MIN * h * w or not _edge_supported(ref, (x0, y0, x1, y1)):
        _dbg("slide_rect rejected", (x0, y0, x1, y1))
        return None
    # one analysis pixel of margin: the ignored bands must never cut into the slide
    return (max(0, x0 - 1) if x0 > 0 else 0, max(0, y0 - 1) if y0 > 0 else 0,
            min(w, x1 + 1), min(h, y1 + 1))


def _outside_slide_area(cand: np.ndarray, content, valid: np.ndarray, ref: np.ndarray):
    """Stage layouts: the slide sits in a rectangle and live video (speaker
    tiles, an animated branded background) sits *beside* it. When live pixels
    lie outside the slide rectangle and that rectangle is clearly the main
    picture (>= ``SLIDE_AREA_MIN`` of the frame), everything outside it is
    ignored - including a second speaker tile or a background animation that
    only shows up now and then. A live tile overlapping the slide rectangle is
    masked as usual. Returns (mask, boxes, rect) or None."""
    h, w = cand.shape
    cx0, cy0, cx1, cy1 = content
    inner = np.zeros((h, w), dtype=bool)
    inner[cy0:cy1, cx0:cx1] = True
    n_out = int(np.count_nonzero(cand & ~inner))
    if n_out < max(8, 0.001 * h * w):
        return None
    mask = ~inner
    out = []
    if cy0 > 0:
        out.append((0, 0, w, cy0))
    if cy1 < h:
        out.append((0, cy1, w, h - cy1))
    if cx0 > 0:
        out.append((0, cy0, cx0, cy1 - cy0))
    if cx1 < w:
        out.append((cx1, cy0, w - cx1, cy1 - cy0))
    # live tiles overlapping the slide rectangle (away from its border)
    core = np.zeros((h, w), dtype=bool)
    core[cy0 + 3:cy1 - 3, cx0 + 3:cx1 - 3] = True
    if np.count_nonzero(cand & core):
        m_in, b_in = _boxes_from(cand & core, int(valid.sum()), MOTION_MAX_AREA, ref)
        if b_in:
            mask |= m_in
            out += b_in
    return mask, out, (cx0, cy0, cx1, cy1)


def _side_panels(boxes, content, h: int, w: int, budget: float):
    """A live box lying entirely beside the slide area (right/left of it, or
    above/below it) is part of a side panel: a webcam strip with one or more
    speaker tiles on a branded background, a ticker bar. Grow it to the whole
    panel so a second speaker tile or a name label appearing there later is
    ignored too. Boxes overlapping the slide area are left as they are."""
    cx0, cy0, cx1, cy1 = content
    tx, ty = 0.03 * w, 0.03 * h
    out = []
    for (x, y, bw, bh) in boxes:
        x0, y0, x1, y1 = x, y, x + bw, y + bh
        if x0 >= cx1 - tx:            # right of the slides
            x0, y0, x1, y1 = max(x0, min(cx1, x0)), 0, w, h
        elif x1 <= cx0 + tx:          # left of the slides
            x0, y0, x1, y1 = 0, 0, min(x1, w) if x1 >= cx0 else cx0, h
        elif y0 >= cy1 - ty:          # below the slides
            x0, y0, x1, y1 = 0, max(y0, min(cy1, y0)), w, h
        elif y1 <= cy0 + ty:          # above the slides
            x0, y0, x1, y1 = 0, 0, w, min(y1, h) if y1 >= cy0 else cy0
        out.append((x0, y0, x1, y1, (x, y, x + bw, y + bh)))
    mask = np.zeros((h, w), dtype=bool)
    res = []
    for x0, y0, x1, y1, orig in out:
        for bx0, by0, bx1, by1 in ((x0, y0, x1, y1), orig):
            trial = mask.copy()
            trial[by0:by1, bx0:bx1] = True
            if np.count_nonzero(trial) <= budget * h * w:
                mask = trial
                res.append((bx0, by0, bx1 - bx0, by1 - by0))
                break
    return mask, res


def _noise_level(frames: np.ndarray, valid: np.ndarray) -> float:
    """Typical frame-to-frame difference of a static picture (99th percentile)."""
    n = len(frames)
    if n < 3:
        return 0.0
    idx = np.unique(np.linspace(0, n - 2, num=min(n - 1, 200)).astype(int))
    vals = []
    for i in idx:
        d = cv2.absdiff(np.asarray(frames[i]), np.asarray(frames[i + 1]))[valid]
        if d.size:
            vals.append(float(np.percentile(d, 99)))
    return float(np.median(vals)) if vals else 0.0


# --------------------------------------------------------------------------- #
# Main entry points
# --------------------------------------------------------------------------- #
def detect_slides(
    video_path: str | os.PathLike,
    options: SlideOptions | dict | None = None,
    on_progress: ProgressFn | None = None,
    *,
    require_slides: bool | None = None,
) -> list[Slide]:
    """Detect slides in ``video_path``. See module docstring for the method."""
    return analyze_video(video_path, options, on_progress, require_slides=require_slides).slides


def analyze_video(
    video_path: str | os.PathLike,
    options: SlideOptions | dict | None = None,
    on_progress: ProgressFn | None = None,
    *,
    require_slides: bool | None = None,
) -> DetectionResult:
    if options is None:
        opts = SlideOptions()
    elif isinstance(options, dict):
        opts = SlideOptions.from_dict(options)
    else:
        opts = options.validated()
    if require_slides is not None:
        opts.require_slides = bool(require_slides)

    last = [-1.0]

    def report(v: float, force: bool = False):
        if on_progress is None:
            return
        v = max(0.0, min(1.0, v))
        if v > last[0] or (force and v >= last[0]):
            last[0] = v
            on_progress(v)

    video_path = str(video_path)
    info = probe_video(video_path)
    if not info.has_video or info.width <= 0 or info.height <= 0:
        raise InvalidInputError(
            f"'{Path(video_path).name}' has no video picture, so there are no slides to find."
        )
    duration = info.duration
    fps = opts.sample_fps
    report(0.0, force=True)

    with tempfile.TemporaryDirectory(prefix="slidepull-") as tmp:
        spool = os.path.join(tmp, "frames.u8")
        n, h, w = _decode_frames(
            video_path, fps, opts.crop, info.width, info.height, duration, spool,
            lambda f: report(0.9 * f),
        )
        frames = np.memmap(spool, dtype=np.uint8, mode="r", shape=(n, h, w))
        try:
            if duration <= 0:
                duration = n / fps
            window = lambda t0, t1, rate: _decode_window(  # noqa: E731
                video_path, t0, t1, rate, opts.crop, info.width, info.height, w, h)
            result = _analyze(frames, opts, fps, duration, report, window=window)
        finally:
            del frames
    report(1.0, force=True)
    if opts.require_slides and not result.slides:
        raise NoSlidesFoundError()
    return result


def _decode_window(video_path: str, t0: float, t1: float, rate: float, crop: Box | None,
                   w0: int, h0: int, aw: int, ah: int) -> np.ndarray:
    """Gray analysis-size frames of [t0, t1] at ``rate`` fps (blurred like the spool)."""
    t0 = max(0.0, t0)
    vf = [f"fps={rate:g}"]
    cf = crop_filter(crop, w0, h0)
    if cf:
        vf.append(cf)
    vf += [f"scale={aw}:{ah}:flags=area", "format=gray"]
    cmd = [ffmpeg_bin(), "-hide_banner", "-nostdin", "-loglevel", "error",
           "-ss", f"{t0:.3f}", "-i", str(video_path), "-t", f"{max(0.1, t1 - t0):.3f}",
           "-an", "-sn", "-dn", "-map", "0:v:0", "-vf", ",".join(vf),
           "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"]
    try:
        out = subprocess.run(cmd, capture_output=True, timeout=60).stdout
    except (OSError, subprocess.SubprocessError):
        return np.zeros((0, ah, aw), np.uint8)
    n = len(out) // (aw * ah)
    fr = np.frombuffer(out[:n * aw * ah], np.uint8).reshape(n, ah, aw)
    return np.stack([cv2.GaussianBlur(x, (3, 3), 0) for x in fr]) if n else fr


def _analyze(frames: np.ndarray, opts: SlideOptions, fps: float, duration: float, report,
             window=None) -> DetectionResult:
    n, h, w = frames.shape
    ignored = _region_mask(opts.ignore_regions, opts.crop, h, w)
    valid = ~ignored
    if valid.sum() < 0.05 * h * w:
        raise InvalidInputError(
            "The ignored regions cover (almost) the whole picture, so there is nothing left "
            "to look at. Remove some ignore regions."
        )
    motion_boxes_px: list[tuple[int, int, int, int]] = []
    slide_rect: tuple[int, int, int, int] | None = None
    if opts.auto_mask_motion:
        mmask, motion_boxes_px, slide_rect = _motion_mask(frames, valid)
        valid = valid & ~mmask
    report(0.93)
    noise = _noise_level(frames, valid)
    th = _thresholds(opts.sensitivity, noise)
    cmp = _Comparer(valid, th)

    # ---- 1. stable runs ---------------------------------------------------- #
    runs: list[tuple[int, int]] = []
    s = 0
    prev = np.asarray(frames[0])
    anchor = prev
    for i in range(1, n):
        cur = np.asarray(frames[i])
        if not (cmp.stable(cur, prev) and cmp.stable(cur, anchor)):
            runs.append((s, i - 1))
            s = i
            anchor = cur
        prev = cur
    runs.append((s, n - 1))
    report(0.97)

    need = max(1, int(math.ceil(opts.min_stable_seconds * fps - 1e-9)))
    step = 1.0 / fps
    t_of = lambda i: i * step  # noqa: E731

    # ---- 2. settled pictures -> slides ------------------------------------- #
    slides: list[Slide] = []
    kept: list[tuple[np.ndarray, int]] = []  # (rep frame, dhash)
    captures: list[float] = []
    ratios: list[float] = []
    # Every *showing* of each kept slide: [start, seconds on screen, capture time].
    # A showing lasts from the slide's start until the next different settled
    # picture starts (real time, not a count of sampled frames).
    showings: list[list[list[float]]] = []
    cur_show: list[float] | None = None
    on_screen: np.ndarray | None = None
    on_screen_slide = -1  # index into ``slides`` of the picture on screen, -1 if a repeat
    last_end = -1  # last frame index of the previous settled run (any kind)
    brief_s = 2.0 * opts.min_stable_seconds

    def close_show(t_end: float) -> None:
        if cur_show is not None and cur_show[1] < 0:
            cur_show[1] = max(0.0, t_end - cur_show[0])

    for (rs, re_) in runs:
        if re_ - rs + 1 < need:
            continue
        rep = _run_picture(frames, rs, re_)
        if cmp.uniform(rep):
            last_end = re_
            continue
        if on_screen is not None:
            changed, score, ratio = cmp.compare(rep, on_screen)
            if not changed:
                # Capture the *latest* settled state of the slide, so a
                # build too small to count as its own slide still ends
                # up in the exported image.
                if on_screen_slide >= 0:
                    captures[on_screen_slide] = (t_of(rs) + t_of(re_)) / 2.0
                if cur_show is not None:
                    cur_show[2] = (t_of(rs) + t_of(re_)) / 2.0
                last_end = re_
                continue
        else:
            score, ratio = 1.0, float("inf")
        # When did this picture start? Walk back over transitional frames that
        # already look like the new picture (codec settling / end of a fade).
        j = rs
        while j - 1 > last_end and not cmp.different(np.asarray(frames[j - 1]), rep)[0]:
            j -= 1
        t_prev_end = t_of(last_end) if last_end >= 0 else 0.0
        if j == last_end + 1 or j == 0:
            start = t_of(j)
        elif t_of(j) - t_prev_end <= 3.0 + step:
            start = (t_prev_end + t_of(j)) / 2.0  # middle of a fade / dissolve
        else:
            start = t_of(j)
        capture = (t_of(rs) + t_of(re_)) / 2.0
        last_end = re_
        close_show(start)
        dh = _dhash(rep, valid)
        on_screen = rep
        if opts.dedupe and kept:
            dup_of = -1
            order = sorted(range(len(kept)), key=lambda i: _hamming(kept[i][1], dh))
            for i in order:
                if _hamming(kept[i][1], dh) > 32:
                    break
                if not cmp.different(rep, kept[i][0])[0]:
                    dup_of = i
                    break
            if dup_of >= 0:
                # a repeat: remember the showing (see "brief first showing" below)
                cur_show = [start, -1.0, capture]
                showings[dup_of].append(cur_show)
                on_screen_slide = -1
                continue
        kept.append((rep, dh))
        captures.append(capture)
        ratios.append(ratio)
        cur_show = [start, -1.0, capture]
        showings.append([cur_show])
        on_screen_slide = len(slides)
        slides.append(Slide(index=len(slides) + 1, start=start, end=duration,
                            capture_time=capture, score=float(score), crop=opts.crop))
    close_show(duration)

    # Sampling at ``sample_fps`` measures a showing to +-1 sample. For the few
    # showings near the "brief" limit, measure the real time on screen by
    # decoding just that stretch at a higher rate.
    if window is not None and brief_s > 0:
        rate = float(min(10.0, max(4.0, 4 * fps)))
        for k, sh in enumerate(showings):
            for x in sh:
                if x[1] >= brief_s + 1.5 * step or x[1] <= 0:
                    continue
                win = window(x[0] - step, x[0] + x[1] + step, rate)
                if not len(win):
                    continue
                best = cur = 0
                for fr in win:
                    cur = cur + 1 if not cmp.different(fr, kept[k][0])[0] else 0
                    best = max(best, cur)
                if best:
                    x[1] = min(x[1] + step, best / rate)

    # Brief first showing: the presenter flashed a slide (clicked past it and
    # came back), then showed it properly later. Dedupe would have dropped the
    # proper showing, so the slide would point at the flash. Move the slide to
    # its first substantial showing (>= 2 x min_stable_seconds) instead.
    shown: list[float] = []
    for k, sh in enumerate(showings):
        first = sh[0]
        if brief_s > 0 and first[1] < brief_s:
            later = next((x for x in sh[1:] if x[1] >= brief_s), None)
            if later is not None:
                slides[k].start = later[0]
                captures[k] = later[2]
                shown.append(later[1])
                continue
        captures[k] = first[2]
        shown.append(first[1])
    full_spans: list[tuple[float, float]] = []
    if slide_rect is not None:
        for k, sh in enumerate(showings):
            if not _edge_supported(np.asarray(kept[k][0]), slide_rect):
                full_spans += [(round(x[0], 2), round(x[0] + max(0.0, x[1]), 2)) for x in sh]
        full_spans.sort()
    order = sorted(range(len(slides)), key=lambda i: slides[i].start)
    slides = [slides[i] for i in order]
    kept = [kept[i] for i in order]
    captures = [captures[i] for i in order]
    ratios = [ratios[i] for i in order]
    shown = [shown[i] for i in order]

    # ---- 3. merge consecutive duplicates ------------------------------------#
    # Two neighbours that are the same slide: near-identical over the slide
    # area, or one is the other shown in a different layout (full screen at
    # the start / end of a webinar vs. inside the stage next to the speaker).
    k = 0
    while k + 1 < len(slides):
        a, b = kept[k][0], kept[k + 1][0]
        same = not cmp.different(a, b)[0]
        prefer_b = False
        if not same and slide_rect is not None:
            if _same_slide_rescaled(a, b, slide_rect):      # a full screen, b in the stage
                same = True
            elif _same_slide_rescaled(b, a, slide_rect):    # b full screen
                same, prefer_b = True, True
        if not same:
            k += 1
            continue
        if prefer_b:  # the full-screen picture is the sharper capture
            captures[k] = captures[k + 1]
            kept[k] = kept[k + 1]
        shown[k] += shown[k + 1]
        ratios[k] = max(ratios[k], ratios[k + 1])
        for lst in (slides, kept, shown, captures, ratios):
            del lst[k + 1]
    for i, sl in enumerate(slides):
        sl.index = i + 1

    # ---- 4. finish ----------------------------------------------------------#
    safe_end = max(0.0, duration - 0.25)
    for k, sl in enumerate(slides):
        sl.start = max(0.0, min(sl.start, duration))
        sl.end = slides[k + 1].start if k + 1 < len(slides) else duration
        sl.end = max(sl.end, sl.start)
        sl.capture_time = captures[k]
        sl.capture_time = min(max(sl.capture_time, sl.start), safe_end) if duration > 0.5 else sl.start
        brief = brief_s > 0 and shown[k] < brief_s
        similar = ratios[k] < NEEDS_CHECK_RATIO
        sl.needs_check = bool(similar or brief)
        sl.check_reason = "brief" if brief else ("similar" if similar else None)
        if slide_rect is not None:
            sl.full_frame = not _edge_supported(np.asarray(kept[k][0]), slide_rect)
    motion_boxes = [(x / w, y / h, bw / w, bh / h) for (x, y, bw, bh) in motion_boxes_px]
    return DetectionResult(slides=slides, duration=duration, motion_boxes=motion_boxes,
                           frames_analysed=n, full_frame_spans=[list(x) for x in full_spans])


__all__ = [
    "SlideOptions",
    "Slide",
    "DetectionResult",
    "detect_slides",
    "analyze_video",
    "crop_filter",
]
