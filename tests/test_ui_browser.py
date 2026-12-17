"""Browser tests for the web UI — SPEC Addendum 1 (Home A / Review B) and Addendum 2 (phone AND PC).

Runs the real app under uvicorn (random port, tmp data dir) and drives it with Playwright + headless
Chromium at 390x844 (mobile, touch) and 1440x900 (desktop). Skips cleanly if Playwright/Chromium is missing.

Selectors: roles / labels / visible text first. For structural pieces without spec'd copy we use these
data-testid hooks (with role-based fallbacks):
    link-input        the Home link field
    stepper           the 4-stage progress stepper (fallback: role=progressbar / <progress>)
    timeline-marker   one per slide on the Review timeline track
    slide-item        one per slide in the Review rail (PC) / thumbnail strip (phone)
Documented exceptions to the 44x44 touch-target rule: timeline markers need a >= 24 px hit area
(Addendum 2). External requests (e.g. Google Fonts) are blocked to simulate offline use; console
errors about those external URLs are ignored (Addendum 1 allows linking Google Fonts).
Screenshots: tests/.cache/screens/{home,home_progress,review}_{mobile,desktop}.png (+ *_360.png).
"""
from __future__ import annotations

import contextlib
import re
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import pytest

pytest.importorskip("playwright.sync_api")
from playwright.sync_api import Error as PWError  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

from helpers import TESTS, jobs_list, make_app  # noqa: E402

SCREENS = TESTS / ".cache" / "screens"
VIEWPORTS = {
    "mobile": dict(viewport={"width": 390, "height": 844}, is_mobile=True, has_touch=True, device_scale_factor=2),
    "desktop": dict(viewport={"width": 1440, "height": 900}),
}
PHONE_360 = dict(viewport={"width": 360, "height": 780}, is_mobile=True, has_touch=True, device_scale_factor=2)
INTERACTIVE = ("button, [role=button], [role=tab], summary, input[type=submit], input[type=button], "
               "input[type=reset]")


# --------------------------------------------------------------------------- live app + browser

class Live:
    def __init__(self, base, data_dir):
        import httpx
        self.base = base
        self.data_dir = data_dir
        self.http = httpx.Client(base_url=base, timeout=30, trust_env=False)

    def get(self, path):
        return self.http.get(path)

    def wait(self, jid, timeout=180):
        t0 = time.time()
        while time.time() - t0 < timeout:
            st = self.http.get(f"/api/jobs/{jid}").json()
            if st["status"] in ("done", "failed"):
                return st
            time.sleep(0.25)
        raise AssertionError(f"job {jid} not finished after {timeout}s")


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    import uvicorn
    data = tmp_path_factory.mktemp("ui") / "data"
    data.mkdir()
    app = make_app(data, workers=1)
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    lv = Live(f"http://127.0.0.1:{port}", data)
    lv.app = app
    deadline = time.time() + 30
    while time.time() < deadline:
        try:
            if lv.get("/api/health").status_code == 200:
                break
        except Exception:
            time.sleep(0.2)
    else:
        pytest.fail("uvicorn did not start")
    yield lv
    srv.should_exit = True
    th.join(10)


@pytest.fixture(scope="module")
def pw_browser():
    with sync_playwright() as p:
        try:
            b = p.chromium.launch(args=["--disable-background-networking", "--disable-component-update",
                                        "--no-first-run", "--autoplay-policy=no-user-gesture-required"])
        except PWError as e:
            pytest.skip(f"headless Chromium not available: {str(e)[:200]}")
        yield b
        b.close()


@pytest.fixture(scope="module")
def jobs(live, server):
    """One finished URL job (clean fixture via HLS) per viewport, created through the API."""
    out = {}
    for vp in VIEWPORTS:
        r = live.http.post("/api/jobs", json={"url": server.url("/media/index.m3u8")})
        assert r.status_code == 202, r.text
        st = live.wait(r.json()["id"])
        assert st["status"] == "done", st
        assert len(st["result"]["slides"]) >= 3, "need >= 3 slides for the review tests"
        out[vp] = st
    return out


@pytest.fixture(params=list(VIEWPORTS))
def vp(request):
    return request.param


@contextlib.contextmanager
def ui(browser, live, ctx_opts, tour=False):
    ctx = browser.new_context(**ctx_opts)
    if not tour:  # the first-open tutorial is tested on its own below
        ctx.add_init_script("try { localStorage.setItem('slidepull.tourSeen', '1'); } catch (e) {}")
    origin = live.base
    ctx.route(lambda url: not url.startswith(origin) and not url.startswith("data:")
              and not url.startswith("blob:"), lambda route: route.abort())
    ctx.set_default_timeout(10000)
    page = ctx.new_page()
    errs = []

    def on_console(m):
        if m.type != "error":
            return
        url = (m.location or {}).get("url") or ""
        if url and not url.startswith(origin):
            return  # blocked external asset (fonts) — allowed
        errs.append(f"console: {m.text} @ {url}")

    page.on("console", on_console)
    page.on("pageerror", lambda e: errs.append(f"pageerror: {e}"))
    try:
        yield page, errs
    finally:
        ctx.close()


def _no_errors(errs):
    assert not errs, "console/page errors:\n" + "\n".join(errs[:20])


def _shot(page, name):
    SCREENS.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(SCREENS / f"{name}.png"), full_page=True)


def _tap(page, loc, mobile):
    loc.scroll_into_view_if_needed()
    if mobile:
        loc.tap()
    else:
        loc.click()


def _visible(loc):
    return loc.filter(visible=True)


def _first_nonempty(*locs):
    for loc in locs:
        v = _visible(loc)
        if v.count() > 0:
            return v
    return _visible(locs[0])


def _poll(fn, timeout=15.0, interval=0.2):
    t0 = time.time()
    val = fn()
    while not val and time.time() - t0 < timeout:
        time.sleep(interval)
        val = fn()
    return val


def _hscroll_width(page):
    return page.evaluate("document.scrollingElement.scrollWidth")


# selectors ------------------------------------------------------------------

def link_input(page):
    return _first_nonempty(page.get_by_test_id("link-input"),
                           page.locator("input[type=url]"),
                           page.get_by_label(re.compile(r"link|url", re.I)).and_(page.locator("input")))


def get_slides_button(page):
    return _visible(page.get_by_role("button", name=re.compile(r"get the slides", re.I))).first


def progress_ui(page):
    return _first_nonempty(page.get_by_test_id("stepper"), page.get_by_role("progressbar"),
                           page.locator("progress"))


def markers(page):
    return _first_nonempty(page.get_by_test_id("timeline-marker"),
                           page.get_by_label(re.compile(r"timeline", re.I)).get_by_role("button"))


def slide_items(page):
    return _first_nonempty(page.get_by_test_id("slide-item"),
                           page.get_by_role("list", name=re.compile(r"^slides$", re.I)).get_by_role("listitem"),
                           page.get_by_role("button", name=re.compile(r"^slide \d+\b(?! at)", re.I)))


def _item_target(item):
    """Click the item's own button if it has one (rail rows / strip thumbnails), else the item."""
    btn = item.get_by_role("button")
    return btn.first if btn.count() else item


def add_button(page):
    return _visible(page.get_by_role("button", name=re.compile(r"^\s*\+?\s*add (slide|here)", re.I))).first


TOUCH_JS = """
(args) => {
  const [markerSel] = args;
  const markers = markerSel ? [...document.querySelectorAll(markerSel)] : [];
  const bad = [];
  for (const el of document.querySelectorAll(args[1])) {
    if (!el.checkVisibility({checkOpacity: true, checkVisibilityCSS: true})) continue;
    let r = el.getBoundingClientRect();
    if (r.width === 0 || r.height === 0) continue;
    const isMarker = markers.some(m => m === el || m.contains(el) || el.contains(m));
    const need = isMarker ? 24 : 44;
    if (r.width + 0.5 >= need && r.height + 0.5 >= need) continue;
    // effective hit area (padding / pseudo-elements): probe points need/2-1 px from the centre
    el.scrollIntoView({block: 'center', inline: 'center', behavior: 'instant'});
    r = el.getBoundingClientRect();
    const cx = r.left + r.width / 2, cy = r.top + r.height / 2, h = need / 2 - 1;
    const ok = [[cx - h, cy], [cx + h, cy], [cx, cy - h], [cx, cy + h]].every(([x, y]) => {
      const t = document.elementFromPoint(x, y); return t && (t === el || el.contains(t)); });
    if (!ok) bad.push(`${el.tagName.toLowerCase()} "${(el.getAttribute('aria-label') || el.innerText || '')
      .trim().replace(/\\s+/g, ' ').slice(0, 40)}" ${Math.round(r.width)}x${Math.round(r.height)} (need ${need})`);
  }
  return bad;
}
"""


def _small_targets(page):
    # tag whatever we identified as timeline markers (testid or role fallback): they only need 24 px
    m = markers(page)
    if m.count():
        m.evaluate_all("els => els.forEach(e => e.setAttribute('data-pw-marker', '1'))")
    return page.evaluate(TOUCH_JS, ["[data-pw-marker]", INTERACTIVE])


# --------------------------------------------------------------------------- Home

def test_home_layout(pw_browser, live, vp):
    mobile = vp == "mobile"
    with ui(pw_browser, live, VIEWPORTS[vp]) as (page, errs):
        page.goto(live.base + "/", wait_until="load")
        assert page.locator('meta[name="viewport"]').count() == 1, "<meta name=viewport> missing"
        head = page.get_by_text(re.compile(r"Paste your recording")).first
        assert head.is_visible(), "headline 'Paste your recording' not visible"
        assert link_input(page).count() >= 1, "link input not found (wanted data-testid=link-input or a " \
                                              "labelled url field)"
        assert link_input(page).first.is_visible()
        assert get_slides_button(page).is_visible(), "'Get the slides' button not visible"
        _shot(page, f"home_{vp}")
        sw = _hscroll_width(page)
        assert sw <= VIEWPORTS[vp]["viewport"]["width"], f"horizontal page scroll: scrollWidth {sw}"
        if mobile:
            bad = _small_targets(page)
            assert not bad, "touch targets < 44 px on phone Home:\n" + "\n".join(bad)
        _no_errors(errs)


def test_phone_headline_and_full_width_button(pw_browser, live):
    with ui(pw_browser, live, VIEWPORTS["mobile"]) as (page, errs):
        page.goto(live.base + "/", wait_until="load")
        h = page.get_by_role("heading", name=re.compile(r"Paste your recording")).first
        fs = float(h.evaluate("e => parseFloat(getComputedStyle(e).fontSize)"))
        assert 26 <= fs <= 42, f"phone headline font-size {fs}px, Addendum 2 says ~34 px"
        btn = get_slides_button(page).bounding_box()
        field = link_input(page).first.bounding_box()
        assert btn["y"] >= field["y"] + field["height"] - 1, "phone: button should stack under the field"
        assert btn["width"] >= field["width"] * 0.9, "phone: 'Get the slides' should be full width"
        _no_errors(errs)


def test_home_submit_shows_progress_and_reaches_review(pw_browser, live, server, vp):
    mobile = vp == "mobile"
    before = {j["id"] for j in jobs_list(live.get("/api/jobs").json())}
    with ui(pw_browser, live, VIEWPORTS[vp]) as (page, errs):
        page.goto(live.base + "/", wait_until="load")
        link_input(page).first.fill(server.url("/media/index.m3u8"))
        _tap(page, get_slides_button(page), mobile)
        new = _poll(lambda: [j["id"] for j in jobs_list(live.get("/api/jobs").json()) if j["id"] not in before],
                    timeout=15)
        assert new, "submitting the form did not create a job"
        jid = new[0]
        assert _poll(lambda: progress_ui(page).count() > 0, timeout=10), \
            "no stage progress shown after submitting (wanted data-testid=stepper or role=progressbar)"
        _shot(page, f"home_progress_{vp}")
        # Addendum 6: a finished job shows its result on Home first; "Review slides" opens the studio
        # (download links also contain /api/jobs/<id>/, so match the studio link itself)
        link = page.locator(f'a[href="/jobs/{jid}"]')
        reached = _poll(lambda: f"/jobs/{jid}" in page.url or _visible(link).count() > 0, timeout=120)
        assert reached, f"UI never landed on / linked to /jobs/{jid}"
        if f"/jobs/{jid}" not in page.url:
            _tap(page, _visible(link).first, mobile)
            page.wait_for_url(re.compile(rf"/jobs/{jid}"), timeout=10000)
        assert live.wait(jid)["status"] == "done"
        _no_errors(errs)


# --------------------------------------------------------------------------- Review

def _open_review(page, live, st):
    page.goto(f"{live.base}/jobs/{st['id']}", wait_until="load")
    n = len(st["result"]["slides"])
    page.locator("video").first.wait_for(state="visible", timeout=15000)
    ok = _poll(lambda: markers(page).count() == n and slide_items(page).count() == n, timeout=15)
    assert ok, f"review never showed {n} markers / slide items"
    page.locator("#rv-title:not([disabled])").wait_for(timeout=10000)  # the job has loaded
    return n


def test_review_layout(pw_browser, live, jobs, vp):
    st = jobs[vp]
    with ui(pw_browser, live, VIEWPORTS[vp]) as (page, errs):
        n = _open_review(page, live, st)
        src = page.locator("video").first.evaluate(
            "v => v.currentSrc || v.getAttribute('src') || (v.querySelector('source') || {}).src || ''")
        assert urlparse(st["result"]["video_url"]).path in src, f"<video> src {src!r} is not the job's mp4"
        assert markers(page).count() == n, \
            f"timeline markers {markers(page).count()} != {n} slides (wanted data-testid=timeline-marker)"
        assert slide_items(page).count() == n, \
            f"slide list/strip items {slide_items(page).count()} != {n} slides (wanted data-testid=slide-item)"
        page.wait_for_timeout(500)
        _shot(page, f"review_{vp}")
        sw = _hscroll_width(page)
        assert sw <= VIEWPORTS[vp]["viewport"]["width"], f"horizontal page scroll: scrollWidth {sw}"
        _no_errors(errs)


def test_review_click_slide_three_seeks_video(pw_browser, live, jobs, vp):
    st = jobs[vp]
    target = st["result"]["slides"][2]["start"]
    with ui(pw_browser, live, VIEWPORTS[vp]) as (page, errs):
        _open_review(page, live, st)
        video = page.locator("video").first
        assert _poll(lambda: video.evaluate("v => v.readyState") >= 1, timeout=15), "video metadata never loaded"
        _tap(page, _item_target(slide_items(page).nth(2)), vp == "mobile")
        ok = _poll(lambda: abs(video.evaluate("v => v.currentTime") - target) <= 1.0, timeout=6)
        assert ok, f"after clicking slide 3, video.currentTime={video.evaluate('v => v.currentTime'):.2f}, " \
                   f"expected ~{target:.2f}"
        _no_errors(errs)


def test_review_downloads_point_at_existing_files(pw_browser, live, jobs, vp):
    st = jobs[vp]
    with ui(pw_browser, live, VIEWPORTS[vp]) as (page, errs):
        _open_review(page, live, st)
        js = "els => els.map(a => a.href)"

        def hrefs():
            return set(page.locator("a[href]").evaluate_all(js))

        found = hrefs()

        def kinds(hs):
            return {k for h in hs for k in ("mp4", "pdf", "zip") if urlparse(h).path.lower().endswith("." + k)}

        # Export / overflow menus may render their links only when opened
        for name in (r"export", r"more|menu|options|download"):
            if kinds(found) >= {"mp4", "pdf", "zip"}:
                break
            btn = _visible(page.get_by_role("button", name=re.compile(name, re.I)))
            if btn.count():
                _tap(page, btn.first, vp == "mobile")
                page.wait_for_timeout(300)
                found |= hrefs()
        assert kinds(found) >= {"mp4", "pdf", "zip"}, f"Download MP4 / PDF / ZIP links missing; hrefs={sorted(found)}"
        for h in sorted(found):
            if urlparse(h).path.lower().endswith((".mp4", ".pdf", ".zip")):
                r = live.http.head(h)
                if r.status_code == 405:  # HEAD not routed: fall back to a 1-byte ranged GET
                    r = live.http.get(h, headers={"Range": "bytes=0-0"})
                assert r.status_code in (200, 206), f"{h} -> {r.status_code}"
        _no_errors(errs)


def test_review_touch_targets_phone(pw_browser, live, jobs):
    with ui(pw_browser, live, VIEWPORTS["mobile"]) as (page, errs):
        _open_review(page, live, jobs["mobile"])
        bad = _small_targets(page)
        assert not bad, "touch targets below 44 px (timeline markers: 24 px) on phone Review:\n" + "\n".join(bad)
        _no_errors(errs)


def test_phone_review_sticky_export_bar(pw_browser, live, jobs):
    st = jobs["mobile"]
    with ui(pw_browser, live, VIEWPORTS["mobile"]) as (page, errs):
        n = _open_review(page, live, st)
        # Addendum 6: the sticky bar is a direct "Download PDF (N slides)" (was "Export N slides" + menu)
        bar = _visible(page.get_by_text(re.compile(r"Download PDF\s*\(\d+\s+slides?\)", re.I))).first
        assert bar.is_visible(), "phone: sticky 'Download PDF (N slides)' bar not visible"
        assert re.search(rf"Download PDF\s*\({n}\s+slide", bar.inner_text(), re.I), bar.inner_text()
        box = bar.bounding_box()
        assert box["y"] + box["height"] <= 844 + 1, "export bar should be on screen (sticky at the bottom)"
        _no_errors(errs)


@pytest.mark.parametrize("page_kind", ["home", "review"])
def test_no_horizontal_scroll_at_360(pw_browser, live, jobs, page_kind):
    with ui(pw_browser, live, PHONE_360) as (page, errs):
        if page_kind == "home":
            page.goto(live.base + "/", wait_until="load")
        else:
            _open_review(page, live, jobs["mobile"])
        _shot(page, f"{page_kind}_360")
        sw = _hscroll_width(page)
        assert sw <= 360, f"{page_kind}: horizontal page scroll at 360 px (scrollWidth {sw})"
        _no_errors(errs)


# --------------------------------------------------------------------------- Addendum 6 (less confusing)

def test_home_one_box_and_more_options(pw_browser, live):
    with ui(pw_browser, live, VIEWPORTS["desktop"]) as (page, errs):
        page.goto(live.base + "/", wait_until="load")
        assert page.get_by_text("Paste a video link, or drop a video file here").is_visible()
        assert page.get_by_role("button", name=re.compile(r"choose a file", re.I)).is_visible()
        hero = page.locator(".hero").inner_text()
        assert ".m3u8" not in hero.split("More options")[0], "no jargon in the main view"
        login = page.get_by_label(re.compile(r"needs my login", re.I))
        assert not login.is_visible(), "login option must be inside the collapsed More options"
        page.get_by_text("More options").click()
        assert page.get_by_label(re.compile(r"only save the video", re.I)).is_visible()
        assert not page.locator("#headers").is_visible()
        login.check()
        assert page.locator("#headers").is_visible(), "ticking 'This link needs my login' reveals the field"
        _no_errors(errs)


def test_finished_job_shows_result_first(pw_browser, live, jobs):
    st = jobs["desktop"]
    n = len(st["result"]["slides"])
    with ui(pw_browser, live, VIEWPORTS["desktop"]) as (page, errs):
        page.add_init_script(f"sessionStorage.setItem('slidepull.active', '{st['id']}')")
        page.goto(live.base + "/", wait_until="load")
        box = page.locator("#home-summary")
        box.wait_for(state="visible", timeout=10000)
        assert re.search(rf"\b{n}\s+slides?", box.inner_text()), box.inner_text()
        pdf = box.get_by_role("link", name=re.compile(r"download pdf", re.I))
        assert urlparse(pdf.get_attribute("href")).path.endswith(".pdf")
        assert box.get_by_role("link", name=re.compile(r"review slides", re.I)).get_attribute("href") == f"/jobs/{st['id']}"
        _no_errors(errs)


def test_review_rename_by_clicking_title(pw_browser, live, server):
    r = live.http.post("/api/jobs", json={"url": server.url("/media/index.m3u8")})
    st = live.wait(r.json()["id"])
    with ui(pw_browser, live, VIEWPORTS["desktop"]) as (page, errs):
        _open_review(page, live, st)
        page.get_by_role("button", name=re.compile(r"rename", re.I)).click()
        page.locator("#rv-title-input").wait_for(timeout=5000)
        box = page.get_by_label("Name of this recording")
        box.fill("Ignore me")
        box.press("Escape")
        assert live.get(f"/api/jobs/{st['id']}").json()["title"] == st["title"], "Esc must cancel"
        page.get_by_role("button", name=re.compile(r"rename", re.I)).click()
        page.locator("#rv-title-input").wait_for(timeout=5000)
        box = page.get_by_label("Name of this recording")
        box.fill("Partner kickoff")
        box.press("Enter")
        ok = _poll(lambda: live.get(f"/api/jobs/{st['id']}").json()["title"] == "Partner kickoff", timeout=10)
        assert ok, (page.evaluate("document.getElementById('toast-text').textContent"),
                    page.evaluate("!!document.getElementById('rv-title-input')"), page.url)
        title_btn = page.get_by_role("button", name=re.compile(r"rename", re.I))
        assert _poll(lambda: title_btn.inner_text() == "Partner kickoff", timeout=5), title_btn.inner_text()
        _no_errors(errs)


def test_review_has_one_set_of_player_controls(pw_browser, live, jobs):
    with ui(pw_browser, live, VIEWPORTS["desktop"]) as (page, errs):
        _open_review(page, live, jobs["desktop"])
        assert page.locator("video[controls]").count() == 1
        assert page.get_by_role("button", name=re.compile(r"^(play|pause)$", re.I)).count() == 0
        assert page.get_by_role("button", name=re.compile(r"previous slide", re.I)).is_visible()
        assert page.get_by_role("button", name=re.compile(r"next slide", re.I)).is_visible()
        # nothing flagged on this job: no filter / Keep all
        if not any(s["needs_check"] for s in jobs["desktop"]["result"]["slides"]):
            assert not page.get_by_role("button", name=re.compile(r"needs a look|keep all", re.I)).is_visible()
        _no_errors(errs)


# --------------------------------------------------------------------------- round 5

def _flag_job(live, st, flags):
    """Mark slides as flagged (with a reason) the way the detector would, in job.json, and restart
    nothing: the live store object is patched through the app's state (same process)."""
    job = live.app.state.store.get(st["id"])
    res = dict(job.result)
    res["slides"] = [dict(s, needs_check=s["index"] in flags, check_reason=flags.get(s["index"]))
                     for s in res["slides"]]
    res["needs_check_count"] = len(flags)
    job.update(result=res)


def test_flagged_slide_explains_why_and_has_one_remove(pw_browser, live, server):
    r = live.http.post("/api/jobs", json={"url": server.url("/media/index.m3u8")})
    st = live.wait(r.json()["id"])
    _flag_job(live, st, {2: "brief", 3: "similar"})
    with ui(pw_browser, live, VIEWPORTS["desktop"]) as (page, errs):
        _open_review(page, live, st)
        assert page.get_by_role("button", name="Keep all (2)").is_visible()
        slides = st["result"]["slides"]
        video = page.locator("video").first
        assert _poll(lambda: video.evaluate("v => v.readyState") >= 1, timeout=15)
        _tap(page, _item_target(slide_items(page).nth(1)), False)
        t = video.evaluate("v => v.currentTime")
        assert slides[1]["start"] + 0.3 <= t <= min(slides[1]["start"] + 1.0, slides[1]["end"]), \
            f"selecting a slide must land inside it (start {slides[1]['start']}), got {t:.2f}"
        note = page.locator("#check-note")
        assert _poll(lambda: note.is_visible(), timeout=5)
        assert "only on screen for a moment" in note.inner_text()
        assert not page.locator("#remove-btn").is_visible(), "flagged: only Keep it / Remove it"
        assert page.get_by_role("button", name="Keep it").is_visible()
        _tap(page, _item_target(slide_items(page).nth(2)), False)
        assert _poll(lambda: "looks a lot like the slide before" in note.inner_text(), timeout=5)
        _tap(page, _item_target(slide_items(page).nth(0)), False)
        assert _poll(lambda: not note.is_visible() and page.locator("#remove-btn").is_visible(), timeout=5)
        # one "Download PDF" visible at a time on PC
        pdfs = _visible(page.get_by_role("link", name=re.compile(r"^\s*download pdf", re.I)))
        assert pdfs.count() == 1, f"{pdfs.count()} 'Download PDF' links visible"
        _no_errors(errs)
    with ui(pw_browser, live, VIEWPORTS["mobile"]) as (page, errs):
        _open_review(page, live, st)
        pdfs = _visible(page.get_by_role("link", name=re.compile(r"download pdf", re.I)))
        assert pdfs.count() == 1, "phone: Download PDF only in the sticky bar"
        _no_errors(errs)


def test_ignored_areas_hidden_until_asked(pw_browser, live, jobs):
    with ui(pw_browser, live, VIEWPORTS["desktop"]) as (page, errs):
        _open_review(page, live, jobs["desktop"])
        layer = page.locator("#mask-layer")
        assert not layer.is_visible(), "masks must be hidden by default"
        page.evaluate("""() => { const l = document.getElementById('mask-layer');
            l.append(Object.assign(document.createElement('div'), {className: 'mask-box'})); }""")
        page.get_by_text("Advanced").click()
        box = page.get_by_label(re.compile(r"show ignored areas", re.I))
        if box.count() and box.is_visible():  # only offered when something was ignored
            box.check()
            assert _poll(lambda: page.evaluate("!document.getElementById('mask-layer').hidden"), timeout=3)
        _no_errors(errs)


def test_home_summary_refreshes_after_review(pw_browser, live, server):
    r = live.http.post("/api/jobs", json={"url": server.url("/media/index.m3u8")})
    st = live.wait(r.json()["id"])
    with ui(pw_browser, live, VIEWPORTS["desktop"]) as (page, errs):
        page.add_init_script(f"sessionStorage.setItem('slidepull.active', '{st['id']}')")
        page.goto(live.base + "/", wait_until="load")
        page.locator("#home-summary").wait_for(state="visible", timeout=10000)
        page.get_by_role("link", name=re.compile(r"review slides", re.I)).click()
        page.wait_for_url(re.compile(rf"/jobs/{st['id']}"))
        _poll(lambda: page.locator("#rv-title:not([disabled])").count() > 0, timeout=10)
        live.http.patch(f"/api/jobs/{st['id']}", json={"title": "Renamed in review"})
        live.http.post(f"/api/jobs/{st['id']}/slides", json={"remove": [1]})
        page.go_back()
        assert _poll(lambda: page.locator("#progress-title").inner_text() == "Renamed in review", timeout=10), \
            page.locator("#progress-title").inner_text()
        n = len(st["result"]["slides"]) - 1
        assert _poll(lambda: re.search(rf"\b{n}\s+slides?", page.locator("#home-summary").inner_text()), timeout=5)
        assert _poll(lambda: "Renamed in review" in page.locator("#recent-list").inner_text(), timeout=5)
        _no_errors(errs)


def test_phone_card_off_has_no_command_up_front(pw_browser, live):
    with ui(pw_browser, live, VIEWPORTS["desktop"]) as (page, errs):
        page.goto(live.base + "/", wait_until="load")
        card = page.locator("#phone-card")
        card.wait_for(state="visible", timeout=10000)
        assert "launcher" in page.locator("#phone-msg").inner_text()
        assert "slidepull serve" not in page.locator("#phone-msg").inner_text()
        assert not page.locator("#phone-cmd").is_visible()
        page.get_by_text("Using the command line?").click()
        assert "slidepull serve --host 0.0.0.0" in page.locator("#phone-cmd").inner_text()
        assert page.locator(".eyebrow").count() == 0, "eyebrow chip removed"
        _no_errors(errs)


def test_app_window_downloads_go_through_native_save(pw_browser, live, jobs):
    """Addendum 7: inside the desktop window (window.pywebview), download links call save_file."""
    st = jobs["desktop"]
    with ui(pw_browser, live, VIEWPORTS["desktop"]) as (page, errs):
        page.add_init_script("""
            window.__saved = [];
            window.pywebview = { api: {
                save_file: (id, path, name) => { window.__saved.push([id, path, name]);
                                                 return Promise.resolve({ok: true, path: '/Users/me/Downloads/' + name}); },
                open_folder: (id) => { window.__opened = id; return Promise.resolve({ok: true}); } } };
        """)
        page.goto(f"{live.base}/jobs/{st['id']}?app=1", wait_until="load")
        page.locator("#rv-title:not([disabled])").wait_for(timeout=10000)
        page.locator("#rv-pdf").click()
        assert _poll(lambda: page.evaluate("window.__saved.length") == 1, timeout=5)
        jid, path, name = page.evaluate("window.__saved[0]")
        assert jid == st["id"] and path == "slides/slides.pdf" and name.endswith("-slides.pdf")
        assert f"/jobs/{st['id']}" in page.url, "the click must not navigate away"
        assert page.get_by_text(re.compile(r"Saved: .*slides\.pdf")).is_visible()
        page.locator("#rv-more-btn").click()
        show = page.get_by_role("menuitem", name=re.compile(r"show in (finder|explorer)", re.I))
        assert show.is_visible()
        show.click()
        assert page.evaluate("window.__opened") == st["id"]
        _no_errors(errs)


def test_browser_has_no_app_only_items(pw_browser, live, jobs):
    with ui(pw_browser, live, VIEWPORTS["desktop"]) as (page, errs):
        _open_review(page, live, jobs["desktop"])
        page.locator("#rv-more-btn").click()
        assert not page.locator("#rv-show-files").is_visible()
        _no_errors(errs)


def test_save_as_choice_persists_and_sets_the_main_download(pw_browser, live, server):
    """Addendum 9: More options -> Save slides as PowerPoint; remembered; the result offers PowerPoint first."""
    before = {j["id"] for j in jobs_list(live.get("/api/jobs").json())}
    with ui(pw_browser, live, VIEWPORTS["desktop"]) as (page, errs):
        page.goto(live.base + "/", wait_until="load")
        page.get_by_text("More options").click()
        assert page.get_by_label("PDF", exact=True).is_checked(), "PDF is the default"
        page.get_by_label("PowerPoint", exact=True).check()
        page.reload(wait_until="load")
        page.get_by_text("More options").click()
        assert page.get_by_label("PowerPoint", exact=True).is_checked(), "the choice is remembered"
        link_input(page).first.fill(server.url("/media/index.m3u8"))
        get_slides_button(page).click()
        new = _poll(lambda: [j["id"] for j in jobs_list(live.get("/api/jobs").json()) if j["id"] not in before],
                    timeout=15)
        assert new
        st = live.wait(new[0])
        assert st["export_formats"] == ["pptx"]
        box = page.locator("#home-summary")
        box.wait_for(state="visible", timeout=60000)
        main = box.locator("a.sum-primary")
        assert main.inner_text().strip() == "Download PowerPoint"
        assert urlparse(main.get_attribute("href")).path.endswith("slides.pptx")
        page.goto(f"{live.base}/jobs/{st['id']}", wait_until="load")
        page.locator("#rv-title:not([disabled])").wait_for(timeout=10000)
        assert page.locator("#rv-pdf").inner_text() == "Download PowerPoint"
        page.locator("#rv-more-btn").click()
        assert page.get_by_role("menuitem", name=re.compile(r"download pdf", re.I)).is_visible()
        r = live.http.get(page.locator("#rv-pdf").get_attribute("href"))
        assert r.status_code == 200 and r.content[:2] == b"PK"
        page.evaluate("localStorage.removeItem('slidepull.format')")
        _no_errors(errs)


# keep last: mutates the per-viewport job
def test_review_add_slide_via_ui(pw_browser, live, jobs, vp):
    st = jobs[vp]
    with ui(pw_browser, live, VIEWPORTS[vp]) as (page, errs):
        n = _open_review(page, live, st)
        slides = st["result"]["slides"]
        t = slides[2]["start"] + 3.0
        video = page.locator("video").first
        assert _poll(lambda: video.evaluate("v => v.readyState") >= 1, timeout=15)
        video.evaluate("(v, t) => { v.pause(); v.currentTime = t; }", t)
        _poll(lambda: abs(video.evaluate("v => v.currentTime") - t) < 0.3, timeout=5)
        page.wait_for_timeout(400)  # let the UI pick up timeupdate/seeked
        btn = add_button(page)
        assert btn.count(), "'+ Add slide at …' / '+ Add here' button not found"
        _tap(page, btn, vp == "mobile")
        grew = _poll(lambda: slide_items(page).count() == n + 1, timeout=30)
        assert grew, f"slide items {slide_items(page).count()} after Add, expected {n + 1}"
        api = live.get(f"/api/jobs/{st['id']}").json()["result"]["slides"]
        assert len(api) == n + 1
        added = [s for s in api if s["manual"]]
        assert added and abs(added[0]["start"] - t) <= 1.0, f"manual slide not at ~{t:.2f}: {added}"
        assert _poll(lambda: markers(page).count() == n + 1, timeout=10), "timeline markers not updated"
        _shot(page, f"review_after_add_{vp}")
        _no_errors(errs)


# ---------------------------------------------------------------- first-open tutorial
def test_tutorial_first_open_and_replay(pw_browser, live, vp):
    opts = VIEWPORTS[vp]
    with ui(pw_browser, live, opts, tour=True) as (page, errs):
        page.goto(live.base + "/", wait_until="load")
        tour = page.locator("#tour")
        tour.wait_for(state="visible")
        assert "Welcome to SlidePull" in page.locator("#tour-title").inner_text()
        page.locator("#tour-next").click()                      # -> step 1
        assert page.locator("#tour-count").inner_text() == "Step 1 of 4"
        assert "m3u8" in page.locator("#tour-body").inner_text()
        page.locator("#tour-next").click()                      # -> step 2: spotlight on the paste box
        assert "tour-spot" in (page.locator("#job-form").get_attribute("class") or "")
        box = page.locator("#tour-card").bounding_box()
        vw = page.viewport_size
        assert box["y"] >= 0 and box["y"] + box["height"] <= vw["height"] + 1, box
        page.locator("#tour-back").click()                      # back works and clears the spotlight
        assert "tour-spot" not in (page.locator("#job-form").get_attribute("class") or "")
        for _ in range(3):
            page.locator("#tour-next").click()
        assert page.locator("#tour-next").inner_text() == "Start using SlidePull"
        page.locator("#tour-next").click()
        tour.wait_for(state="hidden")
        assert page.evaluate("localStorage.getItem('slidepull.tourSeen')") == "1"
        page.reload(wait_until="load")                          # not shown again
        page.wait_for_timeout(300)
        assert not tour.is_visible()
        if opts.get("is_mobile") or (opts.get("viewport") or {}).get("width", 1280) < 700:
            toggle = page.locator("#nav-toggle")
            if toggle.is_visible():
                toggle.click()
        page.locator("#tour-open").click()                      # replay from the top bar
        tour.wait_for(state="visible")
        page.keyboard.press("Escape")
        tour.wait_for(state="hidden")
        _no_errors(errs)


def test_save_as_choice_is_on_the_main_box(pw_browser, live):
    with ui(pw_browser, live, VIEWPORTS[list(VIEWPORTS)[0]]) as (page, errs):
        page.goto(live.base + "/", wait_until="load")
        seg = page.locator("#save-as")
        assert seg.is_visible()                                 # not hidden under More options
        page.locator("#save-as label", has_text="PowerPoint").click()
        assert page.evaluate("document.querySelector('input[name=save-as]:checked').value") == "pptx"
        _no_errors(errs)
