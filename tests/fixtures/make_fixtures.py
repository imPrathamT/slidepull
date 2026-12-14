"""Synthetic webinar fixtures with KNOWN ground truth for the SlidePull test-suite.

Run standalone:  python tests/fixtures/make_fixtures.py [--force]
Everything is cached under tests/.cache/ (git-ignored):

  .cache/videos/<name>.mp4         synthetic webinar (25 fps, libx264 ultrafast, AAC 440 Hz tone)
  .cache/videos/<name>.json        ground truth (slide start times, ground-truth slide renders, notes)
  .cache/videos/<name>_gt/*.png    the exact slide images (no overlays) used to build the video
  .cache/www/...                   HLS trees served by the tests' local HTTP server
  .cache/misc/...                  odd inputs (non-playlist text etc.)

Slide-detection fixtures (ground-truth start = start of the slide's stable run):
  clean    6 slides, hard cuts, 1280x720
  cursor   6 slides + mouse cursor moving every frame + blinking text caret  -> no extra slides
  webcam   6 slides + 240x135 bottom-right tile of moving noise/shapes      -> no extra slides
  fades    6 slides joined by 0.8 s cross-dissolves                         -> exactly one per slide
  builds   a slide whose bullet cards appear one at a time (each build = a slide)
  revisit  presenter goes back to slide 2 later (+ a 0.6 s accidental flash of another slide);
           dedupe=True drops the revisit, dedupe=False keeps it ("slides_no_dedupe")
  black    3 s of black lead-in and a 2 s near-black gap                     -> black never a slide
  subtle   graded small/low-contrast changes, used only for "sensitivity" behaviour (no strict GT)
  stage    "stage" layout like a real webinar platform: the slide sits in a box (x 6-742, y 63-477 of
           960x540) on an animated background, a speaker webcam box beside it on the right (a second
           tile joins for a while), 6 s full-screen title + 8 s animated intro at the start and the
           last slide full-screen at the end; includes two incremental builds -> one entry per slide
  flash    a slide flashed for 2.6 s (presenter clicked ahead and back), shown properly later; a
           slide shown for only 2.8 s -> the flashed slide starts at its proper showing, the 2.8 s one
           is marked needs_check
  sidestrip slide in the left ~75% (full height), a full-height right strip with an animated
           background and a moving "person"; includes one build -> one entry per slide
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFont

HERE = Path(__file__).resolve().parent
TESTS = HERE.parent
CACHE = TESTS / ".cache"
VIDEOS = CACHE / "videos"
WWW = CACHE / "www"
MISC = CACHE / "misc"
STAMP = CACHE / "stamp.json"

FPS = 25
COOKIE = "session=abc123"
AES_KEY = bytes.fromhex("8f1c2e3d4b5a69788796a5b4c3d2e1f0")
AES_IV = "0x000102030405060708090a0b0c0d0e0f"
WIDEVINE = "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"

# --------------------------------------------------------------------------- fonts / themes

_FONT_DIRS = [Path("/usr/share/fonts/truetype/dejavu"), Path("/usr/share/fonts/dejavu")]
_font_cache: dict = {}


def _font(size: int, style: str = "regular"):
    key = (size, style)
    if key in _font_cache:
        return _font_cache[key]
    name = {"regular": "DejaVuSans.ttf", "bold": "DejaVuSans-Bold.ttf",
            "italic": "DejaVuSans-Oblique.ttf"}[style]
    f = None
    for d in _FONT_DIRS:
        try:
            f = ImageFont.truetype(str(d / name), size)
            break
        except OSError:
            continue
    if f is None:
        f = ImageFont.load_default(size=size)
    _font_cache[key] = f
    return f


def _mix(c1, c2, a):
    """a=0 -> c1, a=1 -> c2"""
    return tuple(int(round(x * (1 - a) + y * a)) for x, y in zip(c1, c2))


THEMES = {
    "blue": dict(bg=(255, 255, 255), fg=(33, 37, 41), accent=(0, 102, 204), muted=(112, 122, 134)),
    "dark": dict(bg=(20, 30, 46), fg=(236, 241, 247), accent=(255, 170, 30), muted=(150, 166, 186)),
    "cream": dict(bg=(249, 245, 236), fg=(52, 42, 32), accent=(196, 64, 52), muted=(140, 122, 104)),
    "green": dict(bg=(238, 246, 241), fg=(22, 58, 40), accent=(28, 148, 88), muted=(92, 128, 110)),
    "purple": dict(bg=(255, 255, 255), fg=(36, 30, 52), accent=(112, 64, 200), muted=(120, 114, 140)),
    "red": dict(bg=(252, 252, 252), fg=(40, 36, 36), accent=(204, 40, 52), muted=(128, 120, 120)),
    "orange": dict(bg=(28, 28, 34), fg=(245, 240, 232), accent=(255, 122, 40), muted=(170, 160, 150)),
    "teal": dict(bg=(255, 255, 255), fg=(30, 40, 44), accent=(0, 128, 128), muted=(116, 128, 132)),
}
PALETTE = [(0, 102, 204), (232, 120, 40), (52, 168, 108), (150, 88, 200), (220, 60, 92)]


# --------------------------------------------------------------------------- slide renderer


class _Canvas:
    """Design space is 1280x720; everything is scaled to the target size."""

    def __init__(self, W, H, theme, bg=None):
        self.W, self.H, self.s, self.t = W, H, W / 1280.0, theme
        self.img = Image.new("RGB", (W, H), bg or theme["bg"])
        self.d = ImageDraw.Draw(self.img)

    def S(self, v):
        return int(round(v * self.s))

    def text(self, x, y, txt, size, color=None, style="regular", anchor="la"):
        self.d.text((self.S(x), self.S(y)), txt, font=_font(max(8, self.S(size)), style),
                    fill=color or self.t["fg"], anchor=anchor)

    def rect(self, x0, y0, x1, y1, fill=None, outline=None, width=1, radius=0):
        box = [self.S(x0), self.S(y0), self.S(x1), self.S(y1)]
        if radius:
            self.d.rounded_rectangle(box, radius=self.S(radius), fill=fill, outline=outline,
                                     width=max(1, self.S(width)))
        else:
            self.d.rectangle(box, fill=fill, outline=outline, width=max(1, self.S(width)))

    def ellipse(self, x0, y0, x1, y1, fill=None, outline=None, width=1):
        self.d.ellipse([self.S(x0), self.S(y0), self.S(x1), self.S(y1)], fill=fill,
                       outline=outline, width=max(1, self.S(width)))

    def line(self, pts, color, width=2):
        self.d.line([(self.S(x), self.S(y)) for x, y in pts], fill=color, width=max(1, self.S(width)))


def _header(c, title):
    c.text(70, 48, title, 44, style="bold")
    c.rect(70, 112, 190, 118, fill=c.t["accent"])


def _footer(c, deck, n):
    c.line([(70, 668), (1210, 668)], _mix(c.t["bg"], c.t["muted"], 0.5), 1)
    c.text(70, 680, deck, 17, color=c.t["muted"])
    c.text(1210, 680, str(n), 17, color=c.t["muted"], anchor="ra")


def _bars(c, x0, y0, x1, y1, cats, vals, boost=None, label_size=20):
    t = c.t
    grid = _mix(t["bg"], t["muted"], 0.25)
    vmax = max(vals) * 1.15
    for k in range(5):
        y = y1 - (y1 - y0) * k / 4
        c.line([(x0, y), (x1, y)], grid, 1)
    c.line([(x0, y0), (x0, y1), (x1, y1)], t["muted"], 2)
    n = len(vals)
    slot = (x1 - x0) / n
    for i, (cat, v) in enumerate(zip(cats, vals)):
        if boost and i == boost[0]:
            v = v * boost[1]
        bx0 = x0 + i * slot + slot * 0.2
        bx1 = x0 + (i + 1) * slot - slot * 0.2
        by = y1 - (y1 - y0) * v / vmax
        c.rect(bx0, by, bx1, y1, fill=PALETTE[i % len(PALETTE)] if i != 0 else t["accent"])
        c.text((bx0 + bx1) / 2, by - 8, f"{v:g}", label_size, anchor="ms")
        c.text((bx0 + bx1) / 2, y1 + 12, cat, label_size, color=t["muted"], anchor="ma")


def render_slide(spec: dict, W: int, H: int) -> Image.Image:
    t = THEMES[spec.get("theme", "blue")]
    lay = spec["layout"]
    deck, n = spec.get("deck", "Webinar"), spec.get("n", 1)

    if lay == "section":
        c = _Canvas(W, H, t, bg=t["accent"])
        c.rect(110, 250, 130, 470, fill=_mix(t["accent"], (255, 255, 255), 0.6))
        c.text(170, 250, spec["title"], 76, color=(255, 255, 255), style="bold")
        c.text(170, 370, spec.get("subtitle", ""), 34, color=(255, 255, 255))
        return c.img

    c = _Canvas(W, H, t)
    if lay == "title":
        c.rect(0, 0, 34, 720, fill=t["accent"])
        c.ellipse(930, 90, 1250, 410, outline=t["accent"], width=14)
        c.ellipse(1060, 360, 1220, 520, fill=_mix(t["bg"], t["accent"], 0.55))
        c.ellipse(980, 500, 1036, 556, fill=t["accent"])
        c.text(110, 230, spec["title"], 54, style="bold")
        c.text(110, 330, spec.get("subtitle", ""), 30, color=t["muted"])
        c.rect(110, 410, 300, 416, fill=t["accent"])
        c.text(110, 450, spec.get("presenter", ""), 26)
        c.text(110, 495, spec.get("date", ""), 22, color=t["muted"])
        return c.img

    if lay == "closing":
        c.rect(0, 560, 1280, 720, fill=t["accent"])
        c.text(640, 210, spec["title"], 80, style="bold", anchor="ma")
        c.text(640, 340, spec.get("subtitle", ""), 34, color=t["muted"], anchor="ma")
        c.text(640, 610, spec.get("contact", ""), 28, color=(255, 255, 255), anchor="ma")
        return c.img

    _header(c, spec["title"])
    if lay == "bullets":
        for i, b in enumerate(spec["bullets"]):
            y = 170 + i * 92
            c.ellipse(84, y + 10, 104, y + 30, fill=t["accent"])
            c.text(128, y, b, 32)
            if spec.get("subs") and i < len(spec["subs"]):
                c.text(128, y + 44, spec["subs"][i], 20, color=t["muted"])
    elif lay == "cards":  # incremental builds
        vis = spec.get("visible", len(spec["cards"]))
        for i, (head, sub) in enumerate(spec["cards"][:vis]):
            y = 150 + i * 124
            c.rect(70, y, 1210, y + 104, fill=_mix(t["bg"], t["accent"], 0.22), radius=16)
            c.rect(96, y + 22, 156, y + 82, fill=t["accent"], radius=10)
            c.text(126, y + 52, str(i + 1), 34, color=(255, 255, 255), style="bold", anchor="mm")
            c.text(186, y + 18, head, 34, style="bold")
            c.text(186, y + 64, sub, 21, color=t["muted"])
    elif lay == "bars":
        _bars(c, 140, 170, 1180, 590, spec["cats"], spec["vals"])
    elif lay == "line":
        x0, y0, x1, y1 = 140, 170, 1000, 590
        grid = _mix(t["bg"], t["muted"], 0.25)
        for k in range(6):
            y = y1 - (y1 - y0) * k / 5
            c.line([(x0, y), (x1, y)], grid, 1)
            c.text(x0 - 14, y, f"{int(spec['ymax'] * k / 5)}", 18, color=t["muted"], anchor="rm")
        for si, series in enumerate(spec["series"]):
            pts = [(x0 + (x1 - x0) * i / (len(series) - 1), y1 - (y1 - y0) * v / spec["ymax"])
                   for i, v in enumerate(series)]
            col = t["accent"] if si == 0 else PALETTE[(si + 1) % len(PALETTE)]
            c.line(pts, col, 6)
            for (px, py) in pts:
                c.ellipse(px - 9, py - 9, px + 9, py + 9, fill=col)
        for li, name in enumerate(spec.get("legend", [])):
            col = t["accent"] if li == 0 else PALETTE[(li + 1) % len(PALETTE)]
            c.rect(1040, 200 + li * 50, 1070, 230 + li * 50, fill=col)
            c.text(1084, 202 + li * 50, name, 22)
    elif lay == "pie":
        box = [c.S(170), c.S(160), c.S(590), c.S(580)]
        total = sum(v for _, v in spec["parts"])
        a0 = -90.0
        for i, (name, v) in enumerate(spec["parts"]):
            a1 = a0 + 360.0 * v / total
            c.d.pieslice(box, a0, a1, fill=PALETTE[i % len(PALETTE)], outline=t["bg"], width=c.S(4))
            a0 = a1
            c.rect(700, 200 + i * 80, 744, 244 + i * 80, fill=PALETTE[i % len(PALETTE)], radius=6)
            c.text(770, 204 + i * 80, f"{name}", 30)
            c.text(1180, 204 + i * 80, f"{100 * v / total:.0f}%", 30, style="bold", anchor="ra")
    elif lay == "two_col":
        for i, b in enumerate(spec["bullets"]):
            y = 180 + i * 110
            c.rect(80, y + 8, 92, y + 20, fill=t["accent"])
            c.text(112, y, b[0], 30, style="bold")
            c.text(112, y + 42, b[1], 21, color=t["muted"])
        # picture placeholder: sky gradient, sun and mountains
        x0, y0, x1, y1 = c.S(700), c.S(160), c.S(1210), c.S(610)
        h = y1 - y0
        grad = np.linspace(0, 1, h, dtype=np.float32)[:, None, None]
        top = np.array(spec.get("sky", (70, 140, 220)), np.float32)
        bot = np.array((250, 214, 160), np.float32)
        sky = (top * (1 - grad) + bot * grad).astype(np.uint8)
        sky = np.repeat(sky, x1 - x0, axis=1)
        c.img.paste(Image.fromarray(sky), (x0, y0))
        c.ellipse(1060, 220, 1150, 310, fill=(255, 236, 120))
        c.d.polygon([(c.S(700), c.S(610)), (c.S(820), c.S(400)), (c.S(930), c.S(520)),
                     (c.S(1040), c.S(360)), (c.S(1210), c.S(610))], fill=(60, 96, 80))
        c.d.polygon([(c.S(700), c.S(610)), (c.S(780), c.S(520)), (c.S(900), c.S(610))],
                    fill=(40, 70, 60))
    elif lay == "table":
        cols = spec["header"]
        rows = spec["rows"]
        x0, y0, x1 = 90, 160, 1190
        rh = 72
        cw = (x1 - x0) / len(cols)
        c.rect(x0, y0, x1, y0 + rh, fill=t["accent"])
        for j, h in enumerate(cols):
            c.text(x0 + j * cw + 20, y0 + 22, h, 25, color=(255, 255, 255), style="bold")
        for i, row in enumerate(rows):
            yy = y0 + rh * (i + 1)
            if i % 2 == 0:
                c.rect(x0, yy, x1, yy + rh, fill=_mix(t["bg"], t["accent"], 0.10))
            for j, cell in enumerate(row):
                c.text(x0 + j * cw + 20, yy + 22, cell, 24)
        c.rect(x0, y0, x1, y0 + rh * (len(rows) + 1), outline=t["muted"], width=2)
    elif lay == "quote":
        c.text(90, 120, "“", 220, color=t["accent"], style="bold")
        for i, ln in enumerate(spec["lines"]):
            c.text(210, 250 + i * 62, ln, 42, style="italic")
        c.text(210, 470, spec.get("author", ""), 26, color=t["muted"])
    elif lay == "bullets_chart":  # used by the "subtle" sensitivity fixture
        hl = spec.get("highlight")
        for i, b in enumerate(spec["bullets"]):
            y = 180 + i * 110
            if hl == i:
                # low-contrast pale-yellow highlight behind one bullet
                c.rect(66, y - 22, 640, y + 78, fill=(250, 232, 160), radius=10)
            c.ellipse(84, y + 10, 104, y + 30, fill=t["accent"])
            c.text(128, y, b, 30)
        _bars(c, 720, 200, 1180, 560, spec["cats"], spec["vals"], boost=spec.get("boost"),
              label_size=18)
        if spec.get("footnote"):
            c.text(90, 600, spec["footnote"], 17, color=t["muted"])
    else:
        raise ValueError(lay)
    _footer(c, deck, n)
    return c.img


# --------------------------------------------------------------------------- decks

def _decks():
    A = dict(theme="blue", deck="Acme Analytics · Q3 Growth Webinar")
    clean = [
        dict(A, layout="title", title="Q3 Growth Webinar", subtitle="How we doubled self-serve signups",
             presenter="Dana Whitfield · Head of Growth", date="September 18, 2026"),
        dict(A, layout="bullets", title="Agenda", bullets=[
            "Where we started in Q2", "Three experiments that worked", "Funnel metrics deep-dive",
            "What we're shipping next", "Live Q&A"]),
        dict(A, layout="bars", title="Signups by channel (thousands)",
             cats=["Organic", "Paid", "Referral", "Partners", "Events"], vals=[42, 31, 18, 12, 7]),
        dict(A, layout="line", title="Weekly active teams", ymax=5000,
             series=[[1200, 1500, 1650, 2100, 2600, 3100, 3700, 4300],
                     [1100, 1180, 1260, 1330, 1400, 1460, 1520, 1600]],
             legend=["2026", "2025"]),
        dict(A, layout="table", title="Experiment results", header=["Experiment", "Variant", "Lift", "p-value"],
             rows=[["Pricing page", "Annual toggle", "+12%", "0.01"], ["Onboarding", "Checklist", "+19%", "<0.01"],
                   ["Trial length", "21 days", "+4%", "0.20"], ["Invite flow", "Slack invite", "+27%", "<0.01"]]),
        dict(A, layout="closing", title="Thank you!", subtitle="Questions? Ask in the chat",
             contact="growth@acme.example"),
    ]
    B = dict(theme="dark", deck="Northwind Engineering · Tech Talk")
    cursor = [
        dict(B, layout="title", title="Event-Driven Architecture", subtitle="Migrating a 10-year-old monolith",
             presenter="Priya Raman · Staff Engineer", date="October 2, 2026"),
        dict(B, layout="two_col", title="Why we moved off the monolith", sky=(40, 60, 120), bullets=[
            ("Deploys took 3 hours", "Every team blocked on one release train"),
            ("Scaling was all-or-nothing", "Peak traffic meant scaling everything"),
            ("Ownership was unclear", "Incidents bounced between teams")]),
        dict(B, layout="line", title="p99 latency after migration (ms)", ymax=900,
             series=[[820, 790, 640, 520, 410, 330, 300, 260]], legend=["p99 checkout"]),
        dict(B, layout="bullets", title="Lessons learned", bullets=[
            "Start with the events, not the services", "Idempotency everywhere",
            "Invest in tracing before splitting", "Keep the schema registry boring"]),
        dict(B, layout="pie", title="Where the engineering time went",
             parts=[("Tooling", 35), ("Data backfills", 25), ("Service code", 28), ("Testing", 12)]),
        dict(B, layout="section", title="Part 2: Live demo", subtitle="Replaying a day of orders"),
    ]
    C = dict(theme="cream", deck="Harbor Finance · FY27 Briefing")
    webcam = [
        dict(C, layout="title", title="FY27 Budget Planning", subtitle="All-hands finance briefing",
             presenter="Marco Bellini · CFO", date="November 6, 2026"),
        dict(C, layout="pie", title="Spend by department",
             parts=[("Engineering", 41), ("Sales", 27), ("Marketing", 18), ("G&A", 14)]),
        dict(C, layout="bars", title="Quarterly revenue ($M)",
             cats=["Q1", "Q2", "Q3", "Q4", "Q1'27"], vals=[18, 21, 24, 29, 33]),
        dict(C, layout="table", title="Headcount plan", header=["Team", "Today", "FY27", "Change"],
             rows=[["Engineering", "142", "171", "+29"], ["Sales", "88", "104", "+16"],
                   ["Support", "40", "46", "+6"], ["Finance", "12", "13", "+1"]]),
        dict(C, layout="quote", title="", lines=["Discipline is the bridge", "between goals and",
                                                  "accomplishment."], author="— Jim Rohn"),
        dict(C, layout="bullets", title="Next steps", bullets=[
            "Department budgets due Dec 1", "Review meetings week of Dec 8",
            "Board approval Jan 15", "Q1 kickoff Feb 2"]),
    ]
    D = dict(theme="green", deck="GreenLeaf People Ops")
    fades = [
        dict(D, layout="title", title="Onboarding that Sticks", subtitle="People Ops monthly webinar",
             presenter="Aisha Okafor · People Partner", date="August 21, 2026"),
        dict(D, layout="bullets", title="The first 90 days", bullets=[
            "Day 1: laptop, buddy, first commit", "Week 1: shadow three customer calls",
            "Month 1: own a small project", "Month 3: lead a retro"]),
        dict(D, layout="two_col", title="The buddy program", sky=(90, 170, 120), bullets=[
            ("One buddy per new hire", "Outside the hire's own team"),
            ("Weekly 30-minute check-in", "For the first eight weeks"),
            ("Buddies get recognition", "Counted in performance reviews")]),
        dict(D, layout="bars", title="Retention at 12 months (%)",
             cats=["2022", "2023", "2024", "2025", "2026"], vals=[71, 74, 80, 86, 91]),
        dict(D, layout="section", title="Part 3: Tooling", subtitle="What we automate and what we don't"),
        dict(D, layout="closing", title="Thanks!", subtitle="Slides and recording to follow",
             contact="peopleops@greenleaf.example"),
    ]
    E = dict(theme="purple", deck="Lumen · Product Roadmap 2027")
    cards = [("Self-serve onboarding", "Get a team live in under ten minutes"),
             ("Usage-based pricing", "Pay for what you use, with spend alerts"),
             ("Enterprise SSO & audit logs", "SAML, SCIM and 13-month log retention"),
             ("Mobile companion app", "Approvals and alerts on iOS and Android")]
    builds = [
        dict(E, layout="title", title="Roadmap 2027", subtitle="What we're building next year",
             presenter="Lena Fischer · VP Product", date="December 4, 2026"),
        dict(E, layout="cards", title="Four bets for 2027", cards=cards, visible=1),
        dict(E, layout="cards", title="Four bets for 2027", cards=cards, visible=2),
        dict(E, layout="cards", title="Four bets for 2027", cards=cards, visible=3),
        dict(E, layout="cards", title="Four bets for 2027", cards=cards, visible=4),
        dict(E, layout="line", title="Projected ARR ($M)", ymax=120,
             series=[[38, 44, 52, 61, 70, 82, 95, 110]], legend=["Plan"]),
        dict(E, layout="closing", title="Thanks for joining", subtitle="Roadmap doc is in the chat",
             contact="product@lumen.example"),
    ]
    F = dict(theme="red", deck="Redwood Security · Awareness Training")
    revisit = [
        dict(F, layout="title", title="Phishing Defense 101", subtitle="Security awareness training",
             presenter="Tom Alvarez · Security Lead", date="July 9, 2026"),
        dict(F, layout="bullets", title="Red flags in an email", bullets=[
            "Urgent tone or a deadline", "Sender domain doesn't match", "Unexpected attachments",
            "Requests for credentials or gift cards"]),
        dict(F, layout="bars", title="Click rate by department (%)",
             cats=["Sales", "Finance", "Eng", "Support", "Legal"], vals=[14, 11, 4, 9, 6]),
        dict(F, layout="table", title="Incident response checklist", header=["Step", "Who", "When", "Tool"],
             rows=[["Report", "Anyone", "Now", "Report button"], ["Triage", "SecOps", "15 min", "SIEM"],
                   ["Contain", "IT", "1 hour", "EDR"], ["Review", "Security", "1 week", "Postmortem"]]),
        dict(F, layout="closing", title="Stay safe out there", subtitle="Report anything suspicious",
             contact="security@redwood.example"),
        # flashed for 0.6 s only (accidental click-through) -- must NOT become a slide
        dict(F, layout="section", title="Appendix", subtitle="Glossary of terms"),
    ]
    G = dict(theme="orange", deck="Orbit Webinars · Support Summit")
    black = [
        dict(G, layout="title", title="Scaling Customer Support", subtitle="Support Summit 2026",
             presenter="Jordan Lee · Director of Support", date="June 12, 2026"),
        dict(G, layout="bullets", title="Ticket volume drivers", bullets=[
            "Billing questions after renewals", "Password resets", "Integrations breaking",
            "Feature how-to questions"]),
        dict(G, layout="pie", title="Contact reasons",
             parts=[("Billing", 34), ("Login", 22), ("Integrations", 26), ("How-to", 18)]),
        dict(G, layout="line", title="First response time (hours)", ymax=12,
             series=[[10, 9, 8, 6, 5, 3.5, 3, 2]], legend=["Median FRT"]),
        dict(G, layout="closing", title="Thank you", subtitle="See you at the next summit",
             contact="support@orbit.example"),
    ]
    H_ = dict(theme="teal", deck="Pilot Program Review")
    base = dict(H_, layout="bullets_chart", title="Pilot results", bullets=[
        "12 clinics enrolled", "Wait times down 18%", "Staff NPS up 9 points"],
        cats=["Jan", "Feb", "Mar", "Apr"], vals=[40, 44, 47, 52])
    subtle = [
        dict(H_, layout="title", title="Pilot Program Review", subtitle="Quarterly steering update",
             presenter="Sam Ortega · Program Manager", date="March 3, 2026"),
        dict(base),
        dict(base, highlight=1),                                  # low-contrast highlight box
        dict(base, highlight=1, boost=(3, 1.3)),                  # one bar grows (small area)
        dict(H_, layout="table", title="Next phase plan", header=["Phase", "Clinics", "Start", "Owner"],
             rows=[["Expand", "30", "May", "Ops"], ["Evaluate", "30", "Aug", "Research"],
                   ["Scale", "120", "Jan", "Program"], ["Review", "-", "Mar", "Board"]]),
        dict(H_, layout="table", title="Next phase plan", header=["Phase", "Clinics", "Start", "Owner"],
             rows=[["Expand", "30", "May", "Ops"], ["Evaluate", "30", "Aug", "Research"],
                   ["Scale", "120", "Jan", "Program"], ["Review", "-", "Mar", "Board"]]),
    ]
    # a footnote on the last one (tiny change)
    subtle[5]["layout"] = "table"
    subtle[5]["footnote"] = True
    S_ = dict(theme="blue", deck="Gridline Research · Webinar")
    s_cards = [("Map the work", "Which tasks create value today"),
               ("Redesign the team", "Smaller teams, broader roles"),
               ("Measure outcomes", "Value delivered, not hours logged")]
    stage = [
        dict(S_, layout="title", title="The Work-Shaped Organization", subtitle="Research webinar",
             presenter="Rina Patel · VP Research", date="December 10, 2026"),
        dict(S_, layout="bullets", title="What executives are asking", bullets=[
            "Will entry-level hiring continue?", "Is expert knowledge still valuable?",
            "Do managers have enough to do?", "Where does value come from?"]),
        dict(S_, layout="cards", title="Three moves for 2027", cards=s_cards, visible=1),
        dict(S_, layout="cards", title="Three moves for 2027", cards=s_cards, visible=2),
        dict(S_, layout="cards", title="Three moves for 2027", cards=s_cards, visible=3),
        dict(S_, layout="bars", title="Teams by size (people)",
             cats=["2-3", "4-6", "7-9", "10-12", "13+"], vals=[12, 31, 28, 17, 9]),
        dict(S_, layout="table", title="Role changes", header=["Role", "Today", "2027", "Change"],
             rows=[["Analyst", "40", "28", "-12"], ["Engineer", "120", "131", "+11"],
                   ["Manager", "30", "22", "-8"], ["Specialist", "18", "35", "+17"]]),
        dict(S_, layout="closing", title="Thank you", subtitle="Rate this session in the panel",
             contact="research@gridline.example"),
    ]
    T_ = dict(theme="green", deck="Fieldwork Ops · Monthly")
    t_cards = [("Fewer handoffs", "One owner per request"),
               ("Shorter cycles", "Weekly instead of monthly")]
    sidestrip = [
        dict(T_, layout="title", title="Operations Review", subtitle="Monthly all-hands",
             presenter="Kai Moreno · COO", date="November 20, 2026"),
        dict(T_, layout="pie", title="Where the hours go",
             parts=[("Field work", 46), ("Travel", 21), ("Admin", 19), ("Training", 14)]),
        dict(T_, layout="cards", title="Two changes this quarter", cards=t_cards, visible=1),
        dict(T_, layout="cards", title="Two changes this quarter", cards=t_cards, visible=2),
        dict(T_, layout="line", title="Requests closed per week", ymax=400,
             series=[[180, 200, 230, 240, 275, 300, 330, 360]], legend=["Closed"]),
        dict(T_, layout="bullets", title="Next steps", bullets=[
            "Roll out the new intake form", "Pilot weekly cycles in two regions", "Review in January"]),
    ]
    for deck in (clean, cursor, webcam, fades, builds, revisit, black, subtle, stage, sidestrip):
        for i, s in enumerate(deck):
            s.setdefault("n", i + 1)
    for s in builds[1:5]:
        s["n"] = 2
    for s in stage[3:5]:
        s["n"] = 3
    for k, s in enumerate(stage[5:], start=4):
        s["n"] = k
    sidestrip[3]["n"] = 3
    for k, s in enumerate(sidestrip[4:], start=4):
        s["n"] = k
    flash = [dict(x) for x in clean[:4]]
    return dict(clean=clean, cursor=cursor, webcam=webcam, fades=fades, builds=builds,
                revisit=revisit, black=black, subtle=subtle, stage=stage, sidestrip=sidestrip, flash=flash)


def _render(spec, W, H):
    img = render_slide(spec, W, H)
    if spec.get("footnote") is True:  # table + footnote variant for "subtle"
        d = ImageDraw.Draw(img)
        s = W / 1280.0
        d.text((int(90 * s), int(625 * s)), "* Clinic counts are preliminary",
               font=_font(max(8, int(17 * s))), fill=THEMES[spec["theme"]]["muted"])
    return img


# --------------------------------------------------------------------------- recipes

def _cuts(starts, ids, duration):
    segs = []
    for k, (s, i) in enumerate(zip(starts, ids)):
        e = starts[k + 1] if k + 1 < len(starts) else duration
        segs.append(("img", s, e, i))
    return segs


def _recipes():
    R = {}
    R["clean"] = dict(size=(1280, 720), duration=48.0, starts=[0.0, 8.0, 15.6, 24.0, 31.2, 40.0])
    R["clean"]["segments"] = _cuts(R["clean"]["starts"], list(range(6)), 48.0)
    R["clean"]["gt_ids"] = list(range(6))

    st = [0.0, 7.4, 15.0, 22.6, 30.0, 38.2]
    R["cursor"] = dict(size=(960, 540), duration=46.0, starts=st, segments=_cuts(st, list(range(6)), 46.0),
                       gt_ids=list(range(6)), overlays=["cursor", "caret"])

    st = [0.0, 8.0, 16.2, 24.0, 32.4, 40.0]
    R["webcam"] = dict(size=(960, 540), duration=48.0, starts=st, segments=_cuts(st, list(range(6)), 48.0),
                       gt_ids=list(range(6)), overlays=["webcam"])

    st = [0.0, 8.0, 16.0, 24.4, 32.0, 40.0]
    segs = []
    fade = 0.8
    for k in range(6):
        s = st[k]
        e = st[k + 1] - fade if k + 1 < 6 else 48.0
        segs.append(("img", s, e, k))
        if k + 1 < 6:
            segs.append(("fade", e, st[k + 1], (k, k + 1)))
    R["fades"] = dict(size=(960, 540), duration=48.0, starts=st, segments=segs, gt_ids=list(range(6)),
                      notes="0.8 s cross-dissolve ends at each listed start (start of the stable run)")

    st = [0.0, 7.0, 13.0, 19.0, 25.0, 31.0, 38.0]
    R["builds"] = dict(size=(960, 540), duration=45.0, starts=st, segments=_cuts(st, list(range(7)), 45.0),
                       gt_ids=list(range(7)), notes="slides 2-5 are incremental builds of one slide")

    # revisit: 1,2,3,(flash),3,4,2,5
    segs = [("img", 0.0, 8.0, 0), ("img", 8.0, 16.0, 1), ("img", 16.0, 20.2, 2), ("img", 20.2, 20.8, 5),
            ("img", 20.8, 24.0, 2), ("img", 24.0, 32.0, 3), ("img", 32.0, 40.0, 1), ("img", 40.0, 48.0, 4)]
    R["revisit"] = dict(size=(960, 540), duration=48.0, starts=[0.0, 8.0, 16.0, 24.0, 40.0], segments=segs,
                        gt_ids=[0, 1, 2, 3, 4],
                        starts_no_dedupe=[0.0, 8.0, 16.0, 24.0, 32.0, 40.0], gt_ids_no_dedupe=[0, 1, 2, 3, 1, 4],
                        notes="slide 2 shown again at 32 s; a different slide flashes for 0.6 s at 20.2 s "
                              "(shorter than min_stable_seconds, never a slide)")

    segs = [("solid", 0.0, 3.0, (0, 0, 0)), ("img", 3.0, 11.0, 0), ("img", 11.0, 19.0, 1),
            ("img", 19.0, 26.0, 2), ("solid", 26.0, 28.0, (17, 17, 19)), ("img", 28.0, 36.0, 3),
            ("img", 36.0, 44.0, 4)]
    R["black"] = dict(size=(960, 540), duration=44.0, starts=[3.0, 11.0, 19.0, 28.0, 36.0], segments=segs,
                      gt_ids=[0, 1, 2, 3, 4], black_intervals=[[0.0, 3.0], [26.0, 28.0]],
                      notes="pure black lead-in 0-3 s; uniform near-black (17,17,19) gap 26-28 s")

    st = [0.0, 8.0, 16.0, 24.0, 32.0, 40.0]
    R["subtle"] = dict(size=(960, 540), duration=48.0, starts=st, segments=_cuts(st, list(range(6)), 48.0),
                       gt_ids=list(range(6)), strict=False,
                       levels=["title", "big change", "low-contrast highlight (~5% area, ~25 luma)",
                               "one bar grows (~1% area)", "big change", "tiny footnote (<0.5%)"],
                       notes="graded changes for sensitivity tests only; no strict ground truth")

    # stage: full-screen title 0-6, animated intro 6-14, then the stage layout 14-75 (title again,
    # same slide), full-screen closing slide 75-80 (same slide as the staged closing slide).
    segs = [("img", 0.0, 6.0, 0), ("anim", 6.0, 14.0, None), ("img", 14.0, 22.0, 0),
            ("img", 22.0, 30.0, 1), ("img", 30.0, 37.0, 2), ("img", 37.0, 44.0, 3), ("img", 44.0, 51.0, 4),
            ("img", 51.0, 59.0, 5), ("img", 59.0, 67.0, 6), ("img", 67.0, 80.0, 7)]
    R["stage"] = dict(size=(960, 540), duration=80.0, starts=[0.0, 22.0, 30.0, 37.0, 44.0, 51.0, 59.0, 67.0],
                      segments=segs, gt_ids=[0, 1, 2, 3, 4, 5, 6, 7], overlays=["stage"],
                      stage_interval=[14.0, 75.0], stage_rect_px=list(STAGE_SLIDE),
                      webcam_rect_px=list(STAGE_CAM),
                      notes="slide boxed at x 6-742, y 63-477 on an animated background with a webcam box "
                            "beside it (a 2nd tile joins 50-66 s); full-screen title 0-6 s, animated intro "
                            "6-14 s, staged title 14-22 s (same slide), full-screen closing 75-80 s (same "
                            "slide); 37 s and 44 s are incremental builds")

    segs = [("img", 0.0, 8.0, 0), ("img", 8.0, 10.6, 1), ("img", 10.6, 16.0, 0), ("img", 16.0, 28.0, 1),
            ("img", 28.0, 30.8, 2), ("img", 30.8, 40.0, 3)]
    R["flash"] = dict(size=(960, 540), duration=40.0, starts=[0.0, 16.0, 28.0, 30.8], segments=segs,
                      gt_ids=[0, 1, 2, 3], brief=[28.0],
                      notes="slide 2 flashed 8-10.6 s then shown properly from 16 s (its start is 16 s); "
                            "slide 3 is on screen for only 2.8 s (needs_check)")

    st = [0.0, 9.0, 17.0, 25.0, 33.0, 41.0]
    R["sidestrip"] = dict(size=(960, 540), duration=50.0, starts=st, segments=_cuts(st, list(range(6)), 50.0),
                          gt_ids=list(range(6)), overlays=["sidestrip"], strip_rect_px=list(STRIP),
                          notes="slide scaled into the left 720 px (full height); right 240 px strip with an "
                                "animated background and a moving person; 25 s is an incremental build")
    return R


# --------------------------------------------------------------------------- overlays

_CURSOR = np.array([[0, 0], [0, 22], [5, 17], [9, 26], [12, 25], [8, 16], [15, 16]], np.float32)


def _ov_cursor(fr, t, rng):
    import cv2
    H, W = fr.shape[:2]
    s = W / 960.0
    x = W * (0.5 + 0.42 * math.sin(2 * math.pi * t / 9.7))
    y = H * (0.5 + 0.38 * math.sin(2 * math.pi * t / 6.3 + 1.0))
    pts = (_CURSOR * 1.3 * s + np.array([x, y], np.float32)).astype(np.int32)
    cv2.fillPoly(fr, [pts], (255, 255, 255), lineType=cv2.LINE_AA)
    cv2.polylines(fr, [pts], True, (0, 0, 0), 1, lineType=cv2.LINE_AA)


def _ov_caret(fr, t, rng):
    H, W = fr.shape[:2]
    if (t % 1.06) < 0.53:
        x, y = int(W * 0.905), int(H * 0.07)
        fr[y:y + int(H * 0.06), x:x + max(2, W // 400)] = (128, 128, 128)


def _ov_webcam(fr, t, rng):
    import cv2
    H, W = fr.shape[:2]
    tw, th, m = 240, 135, 12
    x0, y0 = W - tw - m, H - th - m
    lo = rng.integers(30, 226, size=(9, 16, 3), dtype=np.uint8)
    tile = cv2.resize(lo, (tw, th), interpolation=cv2.INTER_LINEAR).astype(np.int16)
    tile += rng.integers(-18, 19, size=tile.shape, dtype=np.int16)
    tile = np.clip(tile, 0, 255).astype(np.uint8)
    cx = int(tw / 2 + 30 * math.sin(2 * math.pi * t / 3.1))
    cy = int(th * 0.42 + 8 * math.sin(2 * math.pi * t / 2.3))
    cv2.ellipse(tile, (cx, th + 10), (75, 45), 0, 0, 360, (40, 50, 90), -1)
    cv2.ellipse(tile, (cx, cy), (28, 36), 0, 0, 360, (150, 180, 225), -1)
    cv2.rectangle(tile, (0, 0), (tw - 1, th - 1), (255, 255, 255), 2)
    fr[y0:y0 + th, x0:x0 + tw] = tile


STAGE_SLIDE = (6, 63, 736, 414)       # x, y, w, h of the slide box in the stage layout (960x540)
STAGE_CAM = (750, 218, 208, 102)      # the speaker's webcam box
STAGE_CAM2 = (750, 110, 208, 102)     # a second speaker joins 50-66 s
STAGE_INTERVAL = (14.0, 75.0)
STRIP = (720, 0, 240, 540)            # sidestrip: the full-height right strip


def _anim_background(H, W, t, base=(20, 60, 150)):
    """A slowly drifting branded background (diagonal waves + a moving glow)."""
    yy, xx = np.mgrid[0:H, 0:W].astype(np.float32)
    wave = np.sin((xx * 0.021 + yy * 0.013) + t * 2.1) * 0.5 + np.sin(xx * 0.008 - t * 1.3) * 0.5
    gx, gy = W * (0.5 + 0.4 * math.sin(t * 0.7)), H * (0.5 + 0.4 * math.cos(t * 0.9))
    glow = np.exp(-(((xx - gx) / (0.35 * W)) ** 2 + ((yy - gy) / (0.45 * H)) ** 2))
    img = np.empty((H, W, 3), np.float32)
    for c, b in enumerate(base):
        img[..., c] = b + 38 * wave + 70 * glow
    return np.clip(img, 0, 255).astype(np.uint8)


def _person_tile(tw, th, t, rng, phase=0.0, wall=(196, 186, 172)):
    import cv2
    tile = np.empty((th, tw, 3), np.uint8)
    tile[:] = wall
    tile = np.clip(tile.astype(np.int16) + rng.integers(-3, 4, size=tile.shape, dtype=np.int16), 0, 255).astype(np.uint8)
    cx = int(tw / 2 + tw * 0.12 * math.sin(2 * math.pi * t / 3.7 + phase))
    cy = int(th * 0.45 + th * 0.06 * math.sin(2 * math.pi * t / 2.3 + phase))
    hr = max(8, int(th * 0.22))
    cv2.ellipse(tile, (cx, th + hr // 2), (int(hr * 2.2), int(hr * 1.6)), 0, 0, 360, (40, 52, 84), -1)
    cv2.ellipse(tile, (cx, cy), (int(hr * 0.8), hr), 0, 0, 360, (172, 132, 110), -1)
    cv2.ellipse(tile, (cx, cy - hr // 2), (int(hr * 0.85), int(hr * 0.6)), 0, 180, 360, (60, 40, 30), -1)
    cv2.rectangle(tile, (4, th - 18), (min(tw - 4, 110), th - 4), (20, 20, 20), -1)
    return tile


def _ov_stage(fr, t, rng):
    """Turn a full-frame slide into the stage layout during STAGE_INTERVAL."""
    import cv2
    if not (STAGE_INTERVAL[0] <= t < STAGE_INTERVAL[1]):
        return
    H, W = fr.shape[:2]
    slide = cv2.resize(fr, (STAGE_SLIDE[2], STAGE_SLIDE[3]), interpolation=cv2.INTER_AREA)
    fr[:] = _anim_background(H, W, t)
    x, y, w, h = STAGE_SLIDE
    fr[y:y + h, x:x + w] = slide
    x, y, w, h = STAGE_CAM
    fr[y:y + h, x:x + w] = _person_tile(w, h, t, rng)
    if 50.0 <= t < 66.0:
        x, y, w, h = STAGE_CAM2
        fr[y:y + h, x:x + w] = _person_tile(w, h, t, rng, phase=1.7, wall=(150, 170, 190))


def _ov_sidestrip(fr, t, rng):
    import cv2
    H, W = fr.shape[:2]
    x, y, w, h = STRIP
    slide = cv2.resize(fr, (x, H), interpolation=cv2.INTER_AREA)
    strip = _anim_background(h, w, t, base=(30, 40, 120))
    person = _person_tile(200, 150, t, rng)
    strip[200:350, 20:220] = person
    fr[:, :x] = slide
    fr[:, x:] = strip


def _anim_frame(H, W, t):
    """Full-screen animated intro (moving shapes on a drifting background)."""
    import cv2
    img = _anim_background(H, W, t * 2.0, base=(10, 30, 90))
    for k in range(5):
        cx = int(W * (0.5 + 0.4 * math.sin(t * (1.1 + 0.3 * k) + k)))
        cy = int(H * (0.5 + 0.35 * math.cos(t * (0.9 + 0.2 * k) + 2 * k)))
        cv2.circle(img, (cx, cy), int(30 + 10 * k), (240, 200 - 30 * k, 60 + 35 * k), -1)
    return img


_OVERLAYS = dict(cursor=_ov_cursor, caret=_ov_caret, webcam=_ov_webcam, stage=_ov_stage, sidestrip=_ov_sidestrip)


# --------------------------------------------------------------------------- encoding

def _run(cmd, **kw):
    return subprocess.run([str(c) for c in cmd], check=True, **kw)


def _ffmpeg(*args):
    _run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args])


def _encode(recipe, images, out_path: Path, seed=1234):
    W, H = recipe["size"]
    dur = recipe["duration"]
    n = int(round(dur * FPS))
    tmp = out_path.with_name(out_path.stem + ".tmp.mp4")
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "pipe:0",
           "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=44100",
           "-map", "0:v", "-map", "1:a", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "18",
           "-pix_fmt", "yuv420p", "-g", "50", "-c:a", "aac", "-b:a", "64k", "-t", f"{dur}",
           "-movflags", "+faststart", str(tmp)]
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE)
    rng = np.random.default_rng(seed)
    ovs = [_OVERLAYS[o] for o in recipe.get("overlays", [])]
    fimgs = {}
    solids = {}
    try:
        for i in range(n):
            t = i / FPS
            seg = next(s for s in recipe["segments"] if s[1] <= t + 1e-9 < s[2])
            kind = seg[0]
            if kind == "img":
                base = images[seg[3]]
            elif kind == "solid":
                rgb = seg[3]
                if rgb not in solids:
                    solids[rgb] = np.full((H, W, 3), rgb, np.uint8)
                base = solids[rgb]
            elif kind == "anim":
                base = _anim_frame(H, W, t)
            else:
                a, b = seg[3]
                for k in (a, b):
                    if k not in fimgs:
                        fimgs[k] = images[k].astype(np.float32)
                alpha = (t - seg[1]) / (seg[2] - seg[1])
                base = (fimgs[a] * (1 - alpha) + fimgs[b] * alpha + 0.5).astype(np.uint8)
            if ovs:
                fr = np.array(base, copy=True)
                for ov in ovs:
                    ov(fr, t, rng)
            else:
                fr = base
            p.stdin.write(np.ascontiguousarray(fr).data)
        p.stdin.close()
    except BrokenPipeError:
        pass
    if p.wait() != 0:
        raise RuntimeError(f"ffmpeg failed encoding {out_path}")
    tmp.replace(out_path)


def change_fraction(a: np.ndarray, b: np.ndarray, width=320, thresh=20) -> float:
    """Rough 'how much of the frame changed' metric (for fixture sanity reports)."""
    import cv2

    def prep(x):
        g = cv2.cvtColor(x, cv2.COLOR_RGB2GRAY)
        h = int(round(g.shape[0] * width / g.shape[1]))
        g = cv2.resize(g, (width, h), interpolation=cv2.INTER_AREA)
        return cv2.GaussianBlur(g, (5, 5), 0).astype(np.int16)

    return float((np.abs(prep(a) - prep(b)) > thresh).mean())


def _build_video(name, recipe, spec_list):
    W, H = recipe["size"]
    gt_dir = VIDEOS / f"{name}_gt"
    gt_dir.mkdir(parents=True, exist_ok=True)
    images = []
    for i, spec in enumerate(spec_list):
        img = _render(spec, W, H)
        img.save(gt_dir / f"slide_{i + 1:02d}.png")
        images.append(np.asarray(img, dtype=np.uint8))
    out = VIDEOS / f"{name}.mp4"
    _encode(recipe, images, out)
    gt = dict(name=name, video=f"{name}.mp4", width=W, height=H, fps=FPS, duration=recipe["duration"],
              slides=recipe["starts"],
              slide_images=[f"{name}_gt/slide_{i + 1:02d}.png" for i in recipe["gt_ids"]],
              all_images=[f"{name}_gt/slide_{i + 1:02d}.png" for i in range(len(spec_list))],
              strict=recipe.get("strict", True), notes=recipe.get("notes", ""))
    if "starts_no_dedupe" in recipe:
        gt["slides_no_dedupe"] = recipe["starts_no_dedupe"]
        gt["slide_images_no_dedupe"] = [f"{name}_gt/slide_{i + 1:02d}.png" for i in recipe["gt_ids_no_dedupe"]]
    if "black_intervals" in recipe:
        gt["black_intervals"] = recipe["black_intervals"]
    if "overlays" in recipe:
        gt["overlays"] = recipe["overlays"]
    if "webcam" in recipe.get("overlays", []):
        gt["webcam_rect_px"] = [W - 240 - 12, H - 135 - 12, 240, 135]
    for key in ("webcam_rect_px", "stage_rect_px", "stage_interval", "strip_rect_px", "brief"):
        if key in recipe:
            gt[key] = recipe[key]
    if "levels" in recipe:
        gt["levels"] = recipe["levels"]
    ids = recipe["gt_ids"]
    gt["consecutive_change_fraction"] = [round(change_fraction(images[ids[k - 1]], images[ids[k]]), 4)
                                         for k in range(1, len(ids))]
    (VIDEOS / f"{name}.json").write_text(json.dumps(gt, indent=2))
    return gt


# --------------------------------------------------------------------------- HLS trees

def _hls(src, out_dir: Path, *, pre=(), opts=("-c", "copy"), seg="seg_%03d.ts", name="index.m3u8",
         key_info=None):
    out_dir.mkdir(parents=True, exist_ok=True)
    extra = ["-hls_key_info_file", key_info] if key_info else []
    _ffmpeg(*pre, "-i", src, *opts, "-f", "hls", "-hls_time", "4", "-hls_playlist_type", "vod",
            "-hls_list_size", "0", *extra, "-hls_segment_filename", out_dir / seg, out_dir / name)


def _insert_key(text: str, keyline: str) -> str:
    out, done = [], False
    for ln in text.splitlines():
        if ln.startswith("#EXTINF") and not done:
            out.append(keyline)
            done = True
        out.append(ln)
    return "\n".join(out) + "\n"


def _build_www(clean_mp4: Path):
    if WWW.exists():
        shutil.rmtree(WWW)
    media = WWW / "media"
    _hls(clean_mp4, media)  # single media playlist, 720p, muxed A/V

    master = WWW / "master"
    _hls(clean_mp4, master / "v720")
    _hls(clean_mp4, master / "v360", opts=("-vf", "scale=640:360", "-c:v", "libx264", "-preset", "ultrafast",
                                           "-crf", "23", "-g", "50", "-c:a", "copy"))
    (master / "master.m3u8").write_text(
        "#EXTM3U\n#EXT-X-VERSION:3\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=900000,AVERAGE-BANDWIDTH=800000,RESOLUTION=640x360,CODECS="avc1.64001e,mp4a.40.2"\n'
        "v360/index.m3u8\n"
        '#EXT-X-STREAM-INF:BANDWIDTH=2800000,AVERAGE-BANDWIDTH=2500000,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2"\n'
        "v720/index.m3u8\n")
    # tie-break: highest resolution first, then highest bandwidth (the 360p claims the most bandwidth)
    (master / "master_tiebreak.m3u8").write_text(
        "#EXTM3U\n#EXT-X-VERSION:3\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=5000000,RESOLUTION=640x360\nv360/index.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=2000000,RESOLUTION=1280x720\nv720/index.m3u8?b=2\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=3000000,RESOLUTION=1280x720\nv720/index.m3u8?b=3\n")

    alt = WWW / "altaudio"
    _hls(clean_mp4, alt / "video", opts=("-an", "-c", "copy"))
    _hls(clean_mp4, alt / "audio_en", opts=("-vn", "-c:a", "copy"))
    _hls("sine=frequency=880:sample_rate=44100", alt / "audio_alt", pre=("-f", "lavfi"),
         opts=("-t", "48", "-c:a", "aac", "-b:a", "64k"))
    (alt / "master.m3u8").write_text(
        "#EXTM3U\n#EXT-X-VERSION:4\n"
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="Commentary",LANGUAGE="en",DEFAULT=NO,AUTOSELECT=NO,'
        'URI="audio_alt/index.m3u8"\n'
        '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="English",LANGUAGE="en",DEFAULT=YES,AUTOSELECT=YES,'
        'URI="audio_en/index.m3u8"\n'
        '#EXT-X-STREAM-INF:BANDWIDTH=2600000,RESOLUTION=1280x720,CODECS="avc1.64001f,mp4a.40.2",AUDIO="aud"\n'
        "video/index.m3u8\n")

    aes = WWW / "aes"
    aes.mkdir(parents=True, exist_ok=True)
    (aes / "enc.key").write_bytes(AES_KEY)
    keyinfo = CACHE / "aes_keyinfo.txt"
    keyinfo.write_text(f"enc.key\n{aes / 'enc.key'}\n{AES_IV[2:]}\n")
    _hls(clean_mp4, aes, key_info=keyinfo)

    drm = WWW / "drm"
    drm.mkdir(parents=True, exist_ok=True)
    for f in media.glob("seg_*.ts"):
        shutil.copy(f, drm / f.name)
    mtxt = (media / "index.m3u8").read_text()
    (drm / "sample_aes.m3u8").write_text(_insert_key(
        mtxt, '#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://drm-key-0001",KEYFORMAT="com.apple.streamingkeydelivery",'
              'KEYFORMATVERSIONS="1"'))
    (drm / "sample_aes_ctr.m3u8").write_text(_insert_key(
        mtxt, f'#EXT-X-KEY:METHOD=SAMPLE-AES-CTR,URI="data:text/plain;base64,AAAAAAAAAAAAAAAAAAAAAA==",'
              f'KEYFORMAT="{WIDEVINE}",KEYFORMATVERSIONS="1"'))
    (drm / "widevine_aes128.m3u8").write_text(_insert_key(
        mtxt, f'#EXT-X-KEY:METHOD=AES-128,URI="drm.key",KEYFORMAT="{WIDEVINE}",KEYFORMATVERSIONS="1"'))
    (drm / "drm.key").write_bytes(AES_KEY)
    (drm / "master.m3u8").write_text(
        "#EXTM3U\n#EXT-X-VERSION:5\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=900000,RESOLUTION=640x360\n../master/v360/index.m3u8\n"
        "#EXT-X-STREAM-INF:BANDWIDTH=2800000,RESOLUTION=1280x720\nsample_aes.m3u8\n")

    garbage = WWW / "garbage"
    garbage.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(7)
    for f in media.glob("seg_*.ts"):
        (garbage / f.name).write_bytes(rng.integers(0, 256, size=200_000, dtype=np.uint8).tobytes())
    (garbage / "index.m3u8").write_text(mtxt)

    html = WWW / "html"
    html.mkdir(parents=True, exist_ok=True)
    (html / "page.m3u8").write_text(
        "<!DOCTYPE html><html><head><title>Sign in</title></head><body><form>Please log in"
        "</form></body></html>\n")

    MISC.mkdir(parents=True, exist_ok=True)
    (MISC / "notes.txt").write_text("These are my meeting notes, not a video.\n")
    (MISC / "not_a_playlist.m3u8").write_text("hello world\nthis is not a playlist\n")


FORMATS = {
    # name: (ffmpeg output options, expectation) -- built from a 640x360 h264/aac copy of "clean"
    "webm_vp9_opus.webm": (["-c:v", "libvpx-vp9", "-deadline", "realtime", "-cpu-used", "8", "-b:v", "400k",
                            "-c:a", "libopus", "-b:a", "64k"], "reencode"),
    "h264.mkv": (["-c", "copy"], "remux"),
    "h264.mov": (["-c", "copy"], "remux"),
    "mpeg4.avi": (["-c:v", "mpeg4", "-q:v", "4", "-c:a", "libmp3lame", "-b:a", "96k"], "reencode"),
    "flv1.flv": (["-c:v", "flv", "-q:v", "4", "-c:a", "libmp3lame", "-b:a", "96k", "-ar", "44100"], "reencode"),
    "h264.ts": (["-c", "copy", "-f", "mpegts"], "remux"),
    "h264.3gp": (["-c", "copy", "-f", "3gp"], "remux"),
    "theora.ogv": (["-c:v", "libtheora", "-q:v", "6", "-c:a", "libvorbis"], "reencode"),
    "wmv2.wmv": (["-c:v", "wmv2", "-b:v", "800k", "-c:a", "wmav2"], "reencode"),
    "mpeg2.mpg": (["-c:v", "mpeg2video", "-q:v", "4", "-c:a", "mp2", "-f", "mpeg"], "reencode"),
    # HEVC and AV1 are converted to H.264: Chromium shows no picture for HEVC, older Safari can't do AV1
    "hevc.mkv": (["-c:v", "libx265", "-preset", "ultrafast", "-x265-params", "log-level=error",
                  "-c:a", "copy"], "reencode"),
}


def _build_formats(clean_mp4: Path):
    """Every container/codec we promise to read, plus HLS/DASH oddities, under www/formats/."""
    fmt = WWW / "formats"
    fmt.mkdir(parents=True, exist_ok=True)
    base = fmt / "base_360p.mp4"
    _ffmpeg("-i", clean_mp4, "-vf", "scale=640:360", "-c:v", "libx264", "-preset", "ultrafast", "-crf", "23",
            "-g", "50", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", base)
    for name, (opts, _exp) in FORMATS.items():
        _ffmpeg("-i", base, *opts, fmt / name)
    shutil.copy(base, fmt / "direct.mp4")                       # used as direct.mp4?token=...
    _moov_to_end(base, fmt / "moov_end.mp4")                      # index (moov) at the END of the file
    _ffmpeg("-i", base, "-vn", "-c:a", "copy", fmt / "audio_only.m4a")
    _ffmpeg("-i", base, "-vn", "-c:a", "libmp3lame", "-b:a", "96k", fmt / "audio_only.mp3")
    # HLS playlist served with no extension (application/octet-stream) and as .txt (text/plain)
    hls = fmt / "hls"
    hls.mkdir(parents=True, exist_ok=True)
    for f in (WWW / "media").glob("seg_*.ts"):
        shutil.copy(f, hls / f.name)
    text = (WWW / "media" / "index.m3u8").read_text()
    (hls / "stream").write_text(text)
    (hls / "playlist.txt").write_text(text)
    # DASH (unencrypted) + a copy of the manifest that declares DRM
    dash = fmt / "dash"
    dash.mkdir(parents=True, exist_ok=True)
    _ffmpeg("-i", base, "-map", "0:v", "-map", "0:a", "-c", "copy", "-f", "dash", "-seg_duration", "4",
            "-use_template", "1", "-use_timeline", "0", "-init_seg_name", "init-$RepresentationID$.m4s",
            "-media_seg_name", "chunk-$RepresentationID$-$Number%05d$.m4s", dash / "manifest.mpd")
    mpd = (dash / "manifest.mpd").read_text()
    (dash / "drm.mpd").write_text(_add_protection(mpd))
    (fmt / "page.html").write_text("<!DOCTYPE html><html><head><title>Webinar</title></head><body>"
                                   "<video src='x.mp4'></video></body></html>\n")
    (fmt / "picture.png").write_bytes(_png_bytes())


def _moov_to_end(src: Path, dst: Path) -> None:
    """Rewrite an mp4 so its index (moov) comes after the media (like a camera / non-faststart
    export): move the box and shift every chunk offset (stco / co64) accordingly."""
    import struct
    data = bytearray(src.read_bytes())
    boxes, i = [], 0
    while i < len(data):
        size, typ = struct.unpack(">I4s", data[i:i + 8])
        if size == 1:
            size = struct.unpack(">Q", data[i + 8:i + 16])[0]
        boxes.append((typ, i, size))
        i += size
    moov = next(b for b in boxes if b[0] == b"moov")
    mdat = next(b for b in boxes if b[0] == b"mdat")
    assert moov[1] < mdat[1], "source must have moov first"
    moov_bytes = bytearray(data[moov[1]:moov[1] + moov[2]])
    shift = -moov[2]

    def patch(buf, start, end):
        j = start
        while j + 8 <= end:
            size, typ = struct.unpack(">I4s", buf[j:j + 8])
            if size < 8:
                break
            if typ in (b"moov", b"trak", b"mdia", b"minf", b"stbl", b"edts", b"dinf"):
                patch(buf, j + 8, j + size)
            elif typ == b"stco":
                n = struct.unpack(">I", buf[j + 12:j + 16])[0]
                for k in range(n):
                    o = j + 16 + 4 * k
                    buf[o:o + 4] = struct.pack(">I", struct.unpack(">I", buf[o:o + 4])[0] + shift)
            elif typ == b"co64":
                n = struct.unpack(">I", buf[j + 12:j + 16])[0]
                for k in range(n):
                    o = j + 16 + 8 * k
                    buf[o:o + 8] = struct.pack(">Q", struct.unpack(">Q", buf[o:o + 8])[0] + shift)
            j += size

    patch(moov_bytes, 0, len(moov_bytes))
    out = data[:moov[1]] + data[moov[1] + moov[2]:] + moov_bytes
    dst.write_bytes(bytes(out))


def _add_protection(mpd: str) -> str:
    import re as _re
    return _re.sub(r"(<AdaptationSet[^>]*>)", r'\1<ContentProtection schemeIdUri="urn:mpeg:dash:mp4protection:2011" '
                   r'value="cenc"/><ContentProtection schemeIdUri="urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"/>',
                   mpd)


def _png_bytes() -> bytes:
    import io as _io
    buf = _io.BytesIO()
    Image.new("RGB", (64, 36), (40, 90, 200)).save(buf, "PNG")
    return buf.getvalue()


def _extras(clean_mp4: Path):
    _ffmpeg("-i", clean_mp4, "-c", "copy", VIDEOS / "clean.mkv")
    _ffmpeg("-i", clean_mp4, "-c", "copy", VIDEOS / "clean.mov")
    # ~5 minute 720p video for the throughput test (stream copy, so it is cheap to make)
    _ffmpeg("-stream_loop", "5", "-i", clean_mp4, "-c", "copy", VIDEOS / "long_720p.mp4")


# --------------------------------------------------------------------------- entry points

def _source_hash() -> str:
    return hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]


def _info() -> dict:
    vids = {}
    for j in sorted(VIDEOS.glob("*.json")):
        gt = json.loads(j.read_text())
        gt["path"] = str(VIDEOS / gt["video"])
        gt["json"] = str(j)
        for key in ("slide_images", "slide_images_no_dedupe", "all_images"):
            if key in gt:
                gt[key] = [str(VIDEOS / p) for p in gt[key]]
        vids[gt["name"]] = gt
    return dict(cache=str(CACHE), videos_dir=str(VIDEOS), www=str(WWW), misc=str(MISC), videos=vids,
                cookie=COOKIE, aes_key=AES_KEY.hex(),
                mkv=str(VIDEOS / "clean.mkv"), mov=str(VIDEOS / "clean.mov"),
                long_720p=str(VIDEOS / "long_720p.mp4"), formats=str(WWW / "formats"),
                format_cases={k: v[1] for k, v in FORMATS.items()})


def ensure_fixtures(force: bool = False, verbose: bool = False) -> dict:
    """Build (or reuse from cache) every fixture. Returns a dict describing them."""
    CACHE.mkdir(parents=True, exist_ok=True)
    with open(CACHE / ".lock", "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        want = _source_hash()
        if not force and STAMP.exists():
            try:
                if json.loads(STAMP.read_text()).get("hash") == want:
                    return _info()
            except ValueError:
                pass
        for d in (VIDEOS, WWW, MISC):
            if d.exists():
                shutil.rmtree(d)
        VIDEOS.mkdir(parents=True)
        decks, recipes = _decks(), _recipes()
        for name, rec in recipes.items():
            gt = _build_video(name, rec, decks[name])
            if verbose:
                print(f"  built {name:8s} {rec['size'][0]}x{rec['size'][1]} {rec['duration']:.0f}s "
                      f"changes={gt['consecutive_change_fraction']}", file=sys.stderr)
        _build_www(VIDEOS / "clean.mp4")
        _build_formats(VIDEOS / "clean.mp4")
        _extras(VIDEOS / "clean.mp4")
        STAMP.write_text(json.dumps({"hash": want}))
        return _info()


if __name__ == "__main__":
    import time

    t0 = time.time()
    info = ensure_fixtures(force="--force" in sys.argv, verbose=True)
    print(json.dumps({k: (v if k != "videos" else sorted(v)) for k, v in info.items()}, indent=2))
    print(f"fixtures ready in {time.time() - t0:.1f}s")
