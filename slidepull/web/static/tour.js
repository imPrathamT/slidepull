/* SlidePull first-open tutorial: a welcome card and four steps. Shown once per device
   (remembered in localStorage), and again from "Tutorial" in the top bar. */
(function () {
  "use strict";
  const SEEN_KEY = "slidepull.tourSeen";
  const tour = document.getElementById("tour");
  if (!tour) return;
  const card = document.getElementById("tour-card");
  const body = document.getElementById("tour-body");
  const nextBtn = document.getElementById("tour-next");
  const backBtn = document.getElementById("tour-back");
  const skipBtn = document.getElementById("tour-skip");
  const countEl = document.getElementById("tour-count");
  const dotsEl = document.getElementById("tour-dots");
  const isMac = /Mac/i.test(navigator.platform || navigator.userAgent);
  const devKeys = isMac ? "<kbd>⌥⌘I</kbd>" : "<kbd>Ctrl+Shift+I</kbd>";
  const arrow = '<div class="arrow" aria-hidden="true">→</div>';

  const steps = [
    { // 0: welcome
      html: `<div class="tour-welcome"><img src="/static/icons/icon-192.png" alt="">
          <div><div class="tour-eyebrow">First time here</div><h2 id="tour-title">Welcome to SlidePull</h2></div></div>
        <p class="muted">Turn a webinar recording into clean slides you can share: a PDF or a PowerPoint.
          SlidePull saves the video, finds every slide and skips the speaker’s camera and repeats.</p>
        <div class="tour-flow"><div><strong>A recording</strong><span>A link or a video file</span></div>${arrow}
          <div><strong>SlidePull</strong><span>Finds each slide</span></div>${arrow}
          <div><strong>Your deck</strong><span>PDF or PowerPoint</span></div></div>
        <p class="muted" style="font-size:13px">4 quick steps, about a minute. Replay it any time from Tutorial.</p>`,
      next: "Show me how", skip: "Skip for now",
    },
    { // 1: get the recording
      html: `<div class="tour-eyebrow">Step 1 of 4</div><h2 id="tour-title">Get your recording</h2>
        <p class="muted">SlidePull needs the video itself: either the file, or the link the video plays from.</p>
        <div class="tour-cols">
          <div><span class="tour-tag">Easiest</span><h3>Download it</h3>
            <p>If the webinar page has a <strong>Download</strong> button, save the video to your computer. You’ll drop that file in next.</p></div>
          <div><span class="tour-tag">No download button?</span><h3>Copy the video’s link</h3>
            <ol><li>Play the recording in Chrome.</li>
              <li>Open developer tools (${devKeys}), then <strong>Network</strong>, and type <strong>m3u8</strong>.</li>
              <li>Right-click the first match → <strong>Copy</strong> → <strong>Copy URL</strong>.</li></ol></div>
        </div>
        <div class="tour-warn"><strong>Paste the link straight away.</strong> These links usually stop working after a few minutes.</div>`,
    },
    { // 2: paste it in (spotlight on the paste box)
      spot: "job-form",
      html: `<div class="tour-eyebrow">Step 2 of 4</div><h2 id="tour-title">Paste it or drop it here</h2>
        <p>Paste the link (the whole message it came in is fine) or drop the video file on this box.</p>
        <p class="muted">Choose <strong>PDF</strong>, <strong>PowerPoint</strong> or <strong>Both</strong>, then click <strong>Get the slides</strong>.</p>`,
    },
    { // 3: check the slides
      html: `<div class="tour-eyebrow">Step 3 of 4</div><h2 id="tour-title">Check the flagged slides</h2>
        <p>SlidePull finds each slide and drops repeats. Amber means it wasn’t sure: <strong>Keep</strong> or <strong>Remove</strong> it.</p>
        <div class="tour-mock" aria-hidden="true"><strong>Slide 16</strong><span class="muted">26:05</span><span class="pill">Needs a look</span>
          <span style="margin-left:auto; display:flex; gap:8px"><span class="mbtn dark">Keep it</span><span class="mbtn">Remove</span></span></div>
        <p class="muted">Missed one? Go to that moment in the video and click <strong>Add slide here</strong>.</p>`,
    },
    { // 4: download
      html: `<div class="tour-eyebrow">Step 4 of 4</div><h2 id="tour-title">Download your deck</h2>
        <p>Get the PowerPoint or PDF from the top of the result. <strong>More</strong> has the slide images and the video.</p>
        <div class="tour-mock" aria-hidden="true"><strong>37 slides</strong><span style="margin-left:auto; display:flex; gap:8px">
          <span class="mbtn mint">Download PowerPoint</span><span class="mbtn">More</span></span></div>
        <p class="muted">Everything stays on this computer, under <strong>Recent</strong>.</p>`,
      next: "Start using SlidePull",
    },
  ];

  let i = 0;
  let spotEl = null;
  let lastFocus = null;

  function clearSpot() {
    if (spotEl) spotEl.classList.remove("tour-spot");
    spotEl = null;
    tour.classList.remove("spot");
    card.style.top = "";
  }

  function place() {
    if (!spotEl) return;
    const r = spotEl.getBoundingClientRect();
    const h = card.offsetHeight;
    const below = r.bottom + 18;
    const above = r.top - h - 18;
    // below the box if it fits, else above it, else pinned to the bottom of the screen
    card.style.top = (below + h < window.innerHeight - 8 ? below : above >= 8 ? above : Math.max(8, window.innerHeight - h - 8)) + "px";
  }

  function render() {
    const s = steps[i];
    clearSpot();
    body.innerHTML = s.html;
    countEl.textContent = i ? `Step ${i} of 4` : "";
    dotsEl.innerHTML = i ? [1, 2, 3, 4].map((k) => `<i class="${k === i ? "on" : ""}"></i>`).join("") : "";
    backBtn.hidden = i === 0;
    nextBtn.textContent = s.next || "Next";
    skipBtn.textContent = s.skip || "Skip tutorial";
    if (s.spot) {
      spotEl = document.getElementById(s.spot);
      if (spotEl && spotEl.offsetParent !== null) {
        spotEl.classList.add("tour-spot");
        tour.classList.add("spot");
        spotEl.scrollIntoView({ block: "center" });
        requestAnimationFrame(place);
      } else {
        spotEl = null;
      }
    }
    nextBtn.focus();
  }

  function open() {
    lastFocus = document.activeElement;
    i = 0;
    tour.hidden = false;
    document.body.style.overflow = "hidden";
    render();
  }

  function close() {
    clearSpot();
    tour.hidden = true;
    document.body.style.overflow = "";
    try { localStorage.setItem(SEEN_KEY, "1"); } catch (e) { /* private mode */ }
    window.scrollTo(0, 0);
    if (lastFocus && lastFocus.focus) lastFocus.focus();
  }

  nextBtn.addEventListener("click", () => { if (i < steps.length - 1) { i++; render(); } else { close(); } });
  backBtn.addEventListener("click", () => { if (i > 0) { i--; render(); } });
  skipBtn.addEventListener("click", close);
  tour.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { e.preventDefault(); close(); }
    if (e.key === "Tab") { // keep focus inside the card
      const f = [...card.querySelectorAll("button:not([hidden])")];
      if (!f.length) return;
      const first = f[0], last = f[f.length - 1];
      if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
      else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
    }
  });
  window.addEventListener("resize", place);

  const opener = document.getElementById("tour-open");
  if (opener) opener.addEventListener("click", open);

  // Hosted version: different wording where the desktop app talks about "this computer".
  fetch("/api/health").then((r) => r.json()).then((h) => {
    if (!h || !h.cloud) return;
    window.SlidePullCloud = true;
    window.SlidePullUploadLimitMb = h.upload_limit_mb || 0;
    steps[4].html = steps[4].html.replace("Everything stays on this computer, under <strong>Recent</strong>.",
      "Your recordings are kept under <strong>Recent</strong> for a while; download what you need.");
    steps[1].html = steps[1].html.replace("save the video to your computer. You’ll drop that file in next.",
      h.upload_limit_mb ? `save the video. You’ll drop that file in next (up to ${h.upload_limit_mb} MB here; paste a link for bigger ones).` : "save the video. You’ll drop that file in next.");
    if (!tour.hidden) render();
  }).catch(() => {});

  let seen = false;
  try { seen = localStorage.getItem(SEEN_KEY) === "1"; } catch (e) { seen = true; }
  const onHome = location.pathname === "/" || location.pathname === "";
  if (!seen && onHome && !/[?&]notour\b/.test(location.search)) open();
  window.SlidePullTour = { open, close };
})();
