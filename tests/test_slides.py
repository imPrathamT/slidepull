"""core/slides.py — the detector. SPEC 'core/slides.py' + Acceptance: precision AND recall >= 0.95 at ±1.5 s."""
from __future__ import annotations

import time

import numpy as np
import pytest

from helpers import (MIN_PR, TOL, frame_distance, grab_gray, load_gray, pr_table, precision_recall)

STRICT = ["clean", "cursor", "webcam", "fades", "builds", "revisit", "black"]


@pytest.fixture(scope="module")
def slides_api():
    from slidepull.core import slides as mod
    return mod


@pytest.fixture(scope="module")
def detect(slides_api, videos):
    cache = {}

    def run(name, **opts):
        key = (name, repr(sorted(opts.items())))
        if key not in cache:
            cache[key] = slides_api.detect_slides(videos[name]["path"], slides_api.SlideOptions(**opts))
        return cache[key]

    return run


def _opts_str(opts):
    return "(defaults)" if not opts else "(" + ", ".join(f"{k}={v}" for k, v in opts.items()) + ")"


def _assert_pr(name, expected, slides, **opts):
    p, r, _ = precision_recall(expected, [s.start for s in slides])
    msg = pr_table(name, expected, slides, extra=_opts_str(opts))
    print(msg)
    assert p >= MIN_PR and r >= MIN_PR, msg


# --------------------------------------------------------------------------- the acceptance bar

def test_slide_options_defaults(slides_api):
    o = slides_api.SlideOptions()
    assert o.sample_fps == 1.0
    assert o.sensitivity == 0.5
    assert o.min_stable_seconds == 1.5
    assert list(o.ignore_regions) == []
    assert o.auto_mask_motion is True
    assert o.dedupe is True
    assert o.crop is None


@pytest.mark.parametrize("name", STRICT)
def test_precision_recall_default_options(detect, videos, name):
    _assert_pr(name, videos[name]["slides"], detect(name))


def test_revisit_kept_when_dedupe_disabled(detect, videos):
    _assert_pr("revisit", videos["revisit"]["slides_no_dedupe"], detect("revisit", dedupe=False), dedupe=False)


def test_revisit_dropped_when_dedupe_enabled(detect, videos):
    got = [s.start for s in detect("revisit")]
    assert not any(abs(t - 32.0) <= TOL for t in got), \
        pr_table("revisit", videos["revisit"]["slides"], detect("revisit")) + "revisit of slide 2 at 32 s was kept"


def test_fades_exactly_one_detection_per_slide(detect, videos):
    slides = detect("fades")
    assert len(slides) == len(videos["fades"]["slides"]), pr_table("fades", videos["fades"]["slides"], slides)


def test_builds_each_build_is_a_slide(detect, videos):
    slides = detect("builds")
    exp = videos["builds"]["slides"]
    _, r, _ = precision_recall(exp, [s.start for s in slides])
    assert r == 1.0, pr_table("builds", exp, slides)


def test_webcam_manual_ignore_region_without_auto_mask(detect, videos):
    v = videos["webcam"]
    x, y, w, h = v["webcam_rect_px"]
    W, H = v["width"], v["height"]
    pad = 8
    region = ((x - pad) / W, (y - pad) / H, (w + 2 * pad) / W, (h + 2 * pad) / H)
    opts = dict(auto_mask_motion=False, ignore_regions=[region])
    _assert_pr("webcam", v["slides"], detect("webcam", **opts), **opts)


def test_crop_restricts_detection_to_region(detect, videos):
    # crop to the slide area left of the webcam tile, auto-mask off: the tile is outside the crop
    v = videos["webcam"]
    x = v["webcam_rect_px"][0]
    opts = dict(auto_mask_motion=False, crop=(0.0, 0.0, (x - 8) / v["width"], 1.0))
    _assert_pr("webcam", v["slides"], detect("webcam", **opts), **opts)


def test_black_frames_are_never_slides(detect, videos):
    v = videos["black"]
    slides = detect("black")
    for s in slides:
        for a, b in v["black_intervals"]:
            assert not (a <= s.capture_time < b), f"slide {s.index} captured inside black interval {a}-{b}"
        frame = grab_gray(v["path"], s.capture_time)
        assert frame.std() >= 3, f"slide {s.index} at {s.capture_time:.2f}s is a black/uniform frame"


def test_first_stable_frame_is_slide_one(detect, videos):
    s = detect("clean")
    assert s and s[0].index == 1 and s[0].start <= TOL, pr_table("clean", videos["clean"]["slides"], s)


# --------------------------------------------------------------------------- Slide record structure

@pytest.mark.parametrize("name", STRICT)
def test_slide_records_well_formed(detect, videos, name):
    slides = detect(name)
    dur = videos[name]["duration"]
    assert slides, f"{name}: no slides detected"
    assert [s.index for s in slides] == list(range(1, len(slides) + 1)), "indices must be 1-based, consecutive"
    starts = [s.start for s in slides]
    assert starts == sorted(starts) and len(set(starts)) == len(starts), f"slides not ordered: {starts}"
    for s in slides:
        assert 0.0 <= s.start <= dur + 0.05
        assert s.start - 1e-6 <= s.capture_time <= s.end + 1e-6, \
            f"slide {s.index}: capture_time {s.capture_time} outside [{s.start}, {s.end}]"
        assert s.end > s.start
        assert 0.0 <= s.score <= 1.0, f"score {s.score} not in 0..1"
        assert s.needs_check in (True, False) and s.manual in (True, False)  # Addendum 1 fields
        assert not s.manual, "detector output must not be flagged manual"


@pytest.mark.parametrize("name", STRICT)
def test_slide_end_is_next_start_or_video_end(detect, videos, name):
    slides = detect(name)
    for a, b in zip(slides, slides[1:]):
        assert a.end == pytest.approx(b.start, abs=0.05), f"slide {a.index}.end={a.end} != next start {b.start}"
    assert slides[-1].end == pytest.approx(videos[name]["duration"], abs=1.0)


@pytest.mark.parametrize("name", STRICT)
def test_capture_frame_shows_the_matched_slide(detect, videos, name):
    """capture_time must sit inside the stable run, away from transitions: the frame there is the slide."""
    v = videos[name]
    slides = detect(name)
    gts = [load_gray(p) for p in v["slide_images"]]
    allimgs = [load_gray(p) for p in v["all_images"]]
    _, _, matches = precision_recall(v["slides"], [s.start for s in slides])
    problems = []
    for i, j in matches:
        s = slides[j]
        fr = grab_gray(v["path"], s.capture_time)
        d = frame_distance(fr, gts[i])
        best = min(frame_distance(fr, g) for g in allimgs)
        if d > 0.12 or d > best + 1e-9:
            problems.append(f"slide {s.index} (expected #{i + 1} @ {v['slides'][i]}s): frame at capture_time "
                            f"{s.capture_time:.2f}s differs from that slide by {d:.1%} (best match {best:.1%})")
    assert not problems, "\n".join(problems)


def test_detect_progress_callback(slides_api, videos):
    seen = []
    slides_api.detect_slides(videos["clean"]["path"], slides_api.SlideOptions(), on_progress=seen.append)
    assert seen, "on_progress never called"
    assert all(0.0 <= x <= 1.0 for x in seen), seen
    assert all(b >= a for a, b in zip(seen, seen[1:])), f"not monotonic: {seen}"


# --------------------------------------------------------------------------- knobs

def test_sensitivity_higher_means_more_slides(detect, videos):
    c0 = len(detect("subtle", sensitivity=0.0))
    c5 = len(detect("subtle", sensitivity=0.5))
    c1 = len(detect("subtle", sensitivity=1.0))
    info = f"subtle fixture slide counts: sens0.0={c0} sens0.5={c5} sens1.0={c1} levels={videos['subtle']['levels']}"
    print(info)
    assert c0 <= c5 <= c1, info
    assert c1 > c0, info


def test_higher_sample_fps_still_accurate(detect, videos):
    _assert_pr("clean", videos["clean"]["slides"], detect("clean", sample_fps=2.0), sample_fps=2.0)


def test_min_stable_longer_than_a_slide_suppresses_it(detect, videos):
    # every slide in 'clean' is shown >= 7.2 s; requiring 9 s of stability must drop most of them
    n_default = len(detect("clean"))
    n_long = len(detect("clean", min_stable_seconds=9.0))
    assert n_long < n_default, f"min_stable_seconds=9 gave {n_long} slides vs {n_default} by default"


def test_detection_throughput(slides_api, fx):
    """SPEC: a 60-min 720p video in < 3 min on 2 cores  ->  scaled: ~288 s of 720p in < 14.4 s (+5 s slack)."""
    from helpers import duration_of
    path = fx["long_720p"]
    dur = duration_of(path)
    t0 = time.time()
    slides_api.detect_slides(path, slides_api.SlideOptions())
    took = time.time() - t0
    budget = dur / 3600.0 * 180.0 + 5.0
    assert took <= budget, f"detect_slides took {took:.1f}s on {dur:.0f}s of 720p (budget {budget:.1f}s)"


# --------------------------------------------------------------------------- stage / side-strip layouts (Addendum 3)

LAYOUTS = ["stage", "sidestrip"]
ROUND2 = ["flash"]


@pytest.fixture(scope="module")
def analyzed(slides_api, videos):
    cache = {}

    def run(name):
        if name not in cache:
            cache[name] = slides_api.analyze_video(videos[name]["path"], slides_api.SlideOptions())
        return cache[name]

    return run


@pytest.mark.parametrize("name", LAYOUTS)
def test_layout_precision_recall(analyzed, videos, name):
    _assert_pr(name, videos[name]["slides"], analyzed(name).slides)


@pytest.mark.parametrize("name", LAYOUTS)
def test_layout_no_near_duplicates(analyzed, videos, name):
    """One entry per slide: as many detections as slides, and no two neighbours show the same picture."""
    v = videos[name]
    slides = analyzed(name).slides
    assert len(slides) == len(v["slides"]), pr_table(name, v["slides"], slides)
    frames = [grab_gray(v["path"], s.capture_time) for s in slides]
    for a, b, sa, sb in zip(frames, frames[1:], slides, slides[1:]):
        if "stage_rect_px" in v:  # compare the slide area only
            x, y, w, h = v["stage_rect_px"]
            sx, sy = 320 / v["width"], 180 / v["height"]
            ys, xs = slice(int(y * sy) + 2, int((y + h) * sy) - 2), slice(int(x * sx) + 2, int((x + w) * sx) - 2)
            a, b = a[ys, xs], b[ys, xs]
        assert frame_distance(a, b) > 0.003, f"{name}: slides {sa.index} and {sb.index} look the same"


def _covered(boxes, rect_px, W, H, need=0.9):
    x, y, w, h = rect_px
    m = np.zeros((H, W), bool)
    for bx, by, bw, bh in boxes:
        m[int(by * H):int(np.ceil((by + bh) * H)), int(bx * W):int(np.ceil((bx + bw) * W))] = True
    return m[y:y + h, x:x + w].mean() >= need


def test_stage_layout_masks_background_and_webcam(analyzed, videos):
    v = videos["stage"]
    res = analyzed("stage")
    W, H = v["width"], v["height"]
    assert res.motion_boxes, "no live regions reported"
    assert _covered(res.motion_boxes, v["webcam_rect_px"], W, H), res.motion_boxes
    # the animated background above and below the slide box is masked too
    x, y, w, h = v["stage_rect_px"]
    assert _covered(res.motion_boxes, [0, 0, W, y - 2], W, H, 0.8), res.motion_boxes
    assert _covered(res.motion_boxes, [0, y + h + 2, W, H - y - h - 2], W, H, 0.8), res.motion_boxes
    # ...but the slide box itself is not
    for bx, by, bw, bh in res.motion_boxes:
        ix = max(0, min(bx + bw, (x + w) / W) - max(bx, x / W))
        iy = max(0, min(by + bh, (y + h) / H) - max(by, y / H))
        assert ix * iy < 0.02 * (w / W) * (h / H), f"motion box {bx, by, bw, bh} covers the slide"


def test_sidestrip_layout_masks_the_strip(analyzed, videos):
    v = videos["sidestrip"]
    res = analyzed("sidestrip")
    assert _covered(res.motion_boxes, v["strip_rect_px"], v["width"], v["height"]), res.motion_boxes
    assert sum(bw * bh for _, _, bw, bh in res.motion_boxes) <= 0.35 + 1e-6


@pytest.mark.parametrize("name", LAYOUTS)
def test_layout_builds_kept(analyzed, videos, name):
    """Incremental builds inside the stage are still separate slides."""
    slides = analyzed(name).slides
    builds = {"stage": [37.0, 44.0], "sidestrip": [25.0]}[name]
    for t in builds:
        assert any(abs(s.start - t) <= TOL for s in slides), pr_table(name, videos[name]["slides"], slides)


@pytest.mark.parametrize("name", LAYOUTS)
def test_layout_needs_check_is_rare(analyzed, name):
    slides = analyzed(name).slides
    assert sum(s.needs_check for s in slides) <= max(1, len(slides) // 7)


def test_corner_webcam_tile_still_only_masks_the_tile(analyzed, videos, slides_api):
    v = videos["webcam"]
    res = slides_api.analyze_video(v["path"], slides_api.SlideOptions())
    assert _covered(res.motion_boxes, v["webcam_rect_px"], v["width"], v["height"]), res.motion_boxes
    assert sum(bw * bh for _, _, bw, bh in res.motion_boxes) <= 0.15, res.motion_boxes


# --------------------------------------------------------------------------- round 2 regressions

def test_flash_then_proper_showing_uses_the_proper_time(analyzed, videos):
    v = videos["flash"]
    slides = analyzed("flash").slides
    _assert_pr("flash", v["slides"], slides)
    assert len(slides) == len(v["slides"]), pr_table("flash", v["slides"], slides)
    assert not any(abs(s.start - 8.0) <= TOL for s in slides), "slide 2 must not point at its 2.6 s flash"
    s2 = min(slides, key=lambda s: abs(s.start - 16.0))
    assert abs(s2.start - 16.0) <= TOL and not s2.needs_check
    assert s2.capture_time >= 16.0, "capture must come from the proper showing"


def test_briefly_shown_slide_is_flagged(analyzed, videos):
    """A slide on screen for 2.8 s (< 2 x min_stable 1.5 s) is flagged; long ones are not."""
    v = videos["flash"]
    slides = analyzed("flash").slides
    for s in slides:
        brief = any(abs(s.start - t) <= TOL for t in v["brief"])
        assert s.needs_check == brief, f"slide {s.index} at {s.start:.1f}s: needs_check={s.needs_check}"


def test_stage_bands_never_cut_into_the_slide(analyzed, videos):
    v = videos["stage"]
    W, H = v["width"], v["height"]
    x, y, w, h = v["stage_rect_px"]
    for bx, by, bw, bh in analyzed("stage").motion_boxes:
        x0, y0, x1, y1 = bx * W, by * H, (bx + bw) * W, (by + bh) * H
        ix = min(x1, x + w) - max(x0, x)
        iy = min(y1, y + h) - max(y0, y)
        assert ix <= 0.5 or iy <= 0.5, f"ignored box {bx, by, bw, bh} overlaps the slide box {v['stage_rect_px']}"


def test_stage_full_frame_spans(analyzed):
    """The full-screen title (0-6 s) and closing slide (75-80 s) are reported as full-frame time."""
    res = analyzed("stage")
    spans = res.full_frame_spans
    covered = lambda t: any(a - 0.5 <= t <= b + 0.5 for a, b in spans)  # noqa: E731
    assert covered(3.0) and covered(77.0), spans
    assert not any(covered(t) for t in (25.0, 40.0, 60.0)), spans
    first, last = res.slides[0], res.slides[-1]
    assert first.full_frame and last.full_frame and not any(s.full_frame for s in res.slides[1:-1])


def test_check_reason_says_why(analyzed, videos):
    """Round 5: a flag carries its reason, so the UI can explain it."""
    slides = analyzed("flash").slides
    brief = [s for s in slides if s.needs_check]
    assert brief and all(s.check_reason == "brief" for s in brief)
    assert all(s.check_reason is None for s in slides if not s.needs_check)
    d = brief[0].to_dict()
    assert d["check_reason"] == "brief"
    from slidepull.core.slides import Slide
    assert Slide.from_dict(d).check_reason == "brief"
    assert Slide.from_dict({**d, "check_reason": "weird"}).check_reason is None
