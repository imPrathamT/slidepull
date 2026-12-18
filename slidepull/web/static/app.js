/* SlidePull UI: Home (paste box, progress, recent jobs) + Review studio. No framework. */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const STAGES = ["probe", "convert", "detect", "export"];
  const LABELS = {
    probe: { active: "Checking the recording", done: "Recording checked", file: ["Checking the file", "File checked"] },
    convert: { active: "Saving the video", done: "Video saved" },
    detect: { active: "Finding the slides", done: "Slides found" },
    export: { active: "Making the PDF", done: "PDF ready" },
  };
  const TERMINAL = ["done", "failed"];
  // The export step names the file(s) the person chose.
  function exportLabels(job) {
    const f = (job && (job.export_formats || (job.result || {}).export_formats)) || ["pdf"];
    if (f.includes("pdf") && f.includes("pptx")) return { active: "Making the PDF and PowerPoint", done: "Files ready" };
    if (f.includes("pptx")) return { active: "Making the PowerPoint", done: "PowerPoint ready" };
    return LABELS.export;
  }
  function stageLabel(job, stage) { return stage === "export" ? exportLabels(job) : LABELS[stage]; }
  const NET_ERROR = "We couldn't reach SlidePull. Check that it's still running, then try again.";

  // ------------------------------------------------------------------ utils
  function fmtTime(sec) {
    sec = Math.max(0, Math.floor(Number(sec) || 0));
    const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
  }
  function fmtBytes(n) {
    if (!n && n !== 0) return "";
    const u = ["B", "KB", "MB", "GB"];
    let i = 0;
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return `${n.toFixed(i ? 1 : 0)} ${u[i]}`;
  }
  function plural(n, word) { return `${n} ${word}${n === 1 ? "" : "s"}`; }
  function aboutLeft(sec) {
    if (!(sec >= 0) || !isFinite(sec)) return "";
    if (sec < 50) return "less than a minute left";
    const m = Math.round(sec / 60);
    if (m < 90) return `about ${plural(m, "minute")} left`;
    return `about ${Math.round(m / 6) / 10} hours left`;
  }

  // ---- links pasted inside other text (chat messages, "<https://…>", "…m3u8).")
  const URL_RE = /(blob:)?(https?:\/\/[^\s<>"'`]+)/gi;
  const TRAILING = ".,;:!?'\"»”’)]}>*_~";
  const PAIRS = { ")": "(", "]": "[", "}": "{" };
  const count = (str, ch) => str.split(ch).length - 1;
  function trimUrl(u) {
    while (u && TRAILING.includes(u.slice(-1))) {
      const ch = u.slice(-1);
      if (PAIRS[ch] && count(u, PAIRS[ch]) >= count(u, ch)) break;
      u = u.slice(0, -1);
    }
    return u;
  }
  /** The first http(s) link in ``text`` (one containing .m3u8 preferred); "blob:…" if that's all; else null. */
  function extractLink(text) {
    if (typeof text !== "string") return null;
    const found = [], blobs = [];
    for (const m of text.matchAll(URL_RE)) {
      const u = trimUrl(m[2]);
      if (u.length <= 8) continue;
      (m[1] ? blobs : found).push(u);
    }
    if (found.length) return found.find((u) => /\.m3u8/i.test(u)) || found[0];
    return blobs.length ? `blob:${blobs[0]}` : null;
  }
  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs || {})) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("on")) node.addEventListener(k.slice(2), v);
      else node.setAttribute(k, v === true ? "" : v);
    }
    for (const c of children.flat()) if (c !== null && c !== undefined && c !== false)
      node.append(c.nodeType ? c : document.createTextNode(String(c)));
    return node;
  }
  function icon(name, size = 18) {
    const ns = "http://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("width", size); svg.setAttribute("height", size); svg.setAttribute("aria-hidden", "true");
    const use = document.createElementNS(ns, "use");
    use.setAttribute("href", `#i-${name}`);
    svg.append(use);
    return svg;
  }
  function safeName(title, ext) {
    const base = (title || "recording").replace(/[^A-Za-z0-9 ._-]+/g, "").trim().replace(/\s+/g, "-") || "recording";
    return `${base}${ext}`;
  }
  function withDownload(url, name) {
    if (!url) return null;
    return `${url}${url.includes("?") ? "&" : "?"}download=${encodeURIComponent(name)}`;
  }
  function bust(url, rev) { return url ? `${url}${url.includes("?") ? "&" : "?"}v=${rev || 0}` : url; }
  function isTyping(t) {
    if (!t) return false;
    const tag = t.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || t.isContentEditable;
  }

  async function api(path, opts = {}) {
    const init = { method: opts.method || "GET", headers: {} };
    if (opts.json !== undefined) {
      init.headers["Content-Type"] = "application/json";
      init.body = JSON.stringify(opts.json);
    }
    let res;
    try { res = await fetch(path, init); } catch (e) { const err = new Error(NET_ERROR); err.status = 0; throw err; }
    let data = null;
    try { data = await res.json(); } catch (e) { data = null; }
    if (!res.ok) {
      const err = new Error((data && data.error) || `Something went wrong (HTTP ${res.status}). Please try again.`);
      err.status = res.status;
      throw err;
    }
    return data;
  }

  /** Follow a job: Server-Sent Events, falling back to polling. Returns stop(). */
  function watchJob(id, onUpdate, onGone) {
    let stopped = false, es = null, timer = null, polling = false;
    const stop = () => { stopped = true; if (es) es.close(); es = null; clearTimeout(timer); };
    const handle = (job) => {
      if (stopped) return;
      onUpdate(job);
      if (TERMINAL.includes(job.status)) stop();
    };
    const poll = async () => {
      if (stopped) return;
      polling = true;
      try {
        handle(await api(`/api/jobs/${encodeURIComponent(id)}`));
      } catch (e) {
        if (e.status === 404) { stop(); if (onGone) onGone(e); return; }
      }
      if (!stopped) timer = setTimeout(poll, 1000);
    };
    if ("EventSource" in window) {
      es = new EventSource(`/api/jobs/${encodeURIComponent(id)}/events`);
      es.onmessage = (ev) => {
        try { handle(JSON.parse(ev.data)); } catch (e) { /* ignore a bad frame */ }
      };
      es.onerror = () => {
        if (stopped) return;
        if (es) es.close();
        es = null;
        if (!polling) poll();
      };
    } else {
      poll();
    }
    return stop;
  }

  // ------------------------------------------------------------------ toast
  let toastTimer = null;
  function toast(text, opts = {}) {
    const t = $("toast"), a = $("toast-action");
    $("toast-text").textContent = text;
    t.classList.toggle("error", !!opts.error);
    if (opts.action) {
      a.hidden = false; a.textContent = opts.action;
      a.onclick = () => { t.hidden = true; opts.onAction(); };
    } else { a.hidden = true; a.onclick = null; }
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, opts.action ? 9000 : opts.error ? 8000 : 4500);
  }

  // ------------------------------------------------------------------ stepper
  function isFileJob(job) {
    return job && job.kind === "upload" && !/\.m3u8?$/i.test(job.source || "");
  }
  function renderStepper(ol, job, extra = {}) {
    ol.textContent = "";
    const skip = job && job.skip_slides;
    const status = job ? job.status : "queued";
    const curIdx = job && job.stage ? STAGES.indexOf(job.stage) : 0;
    STAGES.forEach((stage, i) => {
      const lab = stageLabel(job, stage);
      let active = lab.active, done = lab.done;
      if (stage === "probe" && isFileJob(job)) [active, done] = LABELS.probe.file;
      let cls = "pending", label = active, pct = null;
      if (skip && (stage === "detect" || stage === "export")) { cls = "skipped"; label = `${lab.active} (skipped)`; }
      else if (extra.uploading !== undefined) {
        if (i === 0) { cls = "active"; label = "Uploading file"; pct = extra.uploading; }
      } else if (status === "done" || i < curIdx) { cls = "done"; label = done; }
      else if (i === curIdx) {
        if (status === "failed") { cls = "failed"; label = `${active}: stopped`; }
        else if (status === "running") { cls = "active"; pct = job.stage_progress || 0; }
      }
      const dot = el("span", { class: "step-dot" });
      if (cls === "done") dot.append(icon("check", 14));
      if (cls === "failed") dot.append(icon("x", 14));
      const top = el("div", { class: "step-top" }, dot,
        el("span", { class: "step-label", text: pct !== null ? `${label} · ${Math.round(pct * 100)}%` : label }));
      const li = el("li", { class: `step ${cls}` }, top);
      if (cls === "done") li.setAttribute("aria-label", `${label}: done`);
      if (pct !== null) {
        const bar = el("div", { class: "bar", role: "progressbar", "aria-valuemin": "0", "aria-valuemax": "100",
          "aria-valuenow": String(Math.round(pct * 100)), "aria-label": label });
        const fill = el("i");
        fill.style.width = `${Math.round(pct * 100)}%`;
        bar.append(fill);
        li.append(bar);
      }
      ol.append(li);
    });
  }

  // ======================================================================
  // Router
  // ======================================================================
  const app = { route: null, stopHome: null, stopReview: null, recentTimer: null };

  function navigate(path, replace = false) {
    if (replace) history.replaceState({}, "", path); else history.pushState({}, "", path);
    route();
  }
  function route() {
    const m = location.pathname.match(/^\/jobs\/([^/]+)\/?$/);
    closeMenus();
    if (m) { showReview(decodeURIComponent(m[1])); }
    else { showHome(); }
  }
  document.addEventListener("click", (e) => {
    const a = e.target.closest("a[data-link]");
    if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const url = new URL(a.href, location.href);
    if (url.origin !== location.origin) return;
    e.preventDefault();
    navigate(url.pathname + url.hash);
  });
  window.addEventListener("popstate", route);

  // ======================================================================
  // Home
  // ======================================================================
  const home = { file: null, jobId: null };

  function showHome() {
    app.route = "home";
    leaveReview();
    document.body.classList.remove("dark", "has-bottom-bar");
    $("review").hidden = true;
    $("home").hidden = false;
    document.title = "SlidePull · Webinar recording to slides";
    loadRecent();
    loadPhoneCard();
    refreshDoneSummary();
    const resume = sessionStorage.getItem("slidepull.active");
    if (resume && !home.jobId) followHomeJob(resume, true);
  }

  // ---- nav toggle (phone)
  $("nav-toggle").addEventListener("click", () => {
    const nav = $("home-nav"), btn = $("nav-toggle");
    const open = !nav.classList.contains("open");
    nav.classList.toggle("open", open);
    btn.setAttribute("aria-expanded", String(open));
  });
  $("home-nav").addEventListener("click", (e) => {
    if (e.target.closest("a")) { $("home-nav").classList.remove("open"); $("nav-toggle").setAttribute("aria-expanded", "false"); }
  });

  // ---- link / file modes
  function setFile(file) {
    home.file = file || null;
    $("link-mode").hidden = !!file;
    $("file-mode").hidden = !file;
    $("login-check-wrap").hidden = !!file;
    if (file) { $("needs-login").checked = false; $("login-box").hidden = true; }
    if (file) {
      $("file-name").textContent = file.name;
      $("file-size").textContent = fmtBytes(file.size);
      // a playlist / manifest by name: it may need the folder it came from (decided for sure on upload)
      $("base-url-wrap").hidden = !/\.(m3u8?|mpd|txt)$/i.test(file.name);
      $("go-btn-file").focus();
    } else {
      $("file-input").value = "";
      $("base-url").value = "";
    }
    showFormError(null);
  }
  function pickFile(file) {
    if (!file) return;
    // Any file: SlidePull decides by its content (a video, a playlist...), not by its name.
    setFile(file);
  }
  $("upload-btn").addEventListener("click", () => $("file-input").click());
  $("file-input").addEventListener("change", (e) => pickFile(e.target.files[0]));
  $("file-clear").addEventListener("click", () => { setFile(null); $("src").focus(); });

  // drag & drop anywhere on the paste box (and the page, for convenience)
  const box = $("job-form");
  let dragDepth = 0;
  const hasFiles = (e) => e.dataTransfer && Array.from(e.dataTransfer.types || []).includes("Files");
  document.addEventListener("dragenter", (e) => {
    if (app.route !== "home" || !hasFiles(e)) return;
    dragDepth++; box.classList.add("dragging");
  });
  document.addEventListener("dragleave", (e) => {
    if (!hasFiles(e)) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) box.classList.remove("dragging");
  });
  document.addEventListener("dragover", (e) => { if (hasFiles(e)) e.preventDefault(); });
  document.addEventListener("drop", (e) => {
    if (!hasFiles(e)) return;
    e.preventDefault();
    dragDepth = 0; box.classList.remove("dragging");
    if (app.route === "home") pickFile(e.dataTransfer.files[0]);
  });

  function showFormError(msg) {
    const box = $("form-error");
    if (!msg) { box.hidden = true; box.textContent = ""; return; }
    box.textContent = "";
    box.append(icon("alert", 20), el("span", { text: msg }));
    box.hidden = false;
  }
  function setBusy(busy) {
    for (const id of ["go-btn", "go-btn-file", "upload-btn", "src"]) $(id).disabled = busy;
    $("go-btn").textContent = busy ? "Starting…" : "Get the slides";
    $("go-btn-file").textContent = busy ? "Uploading…" : "Get the slides";
  }

  function showPasteHint(msg) {
    const h = $("paste-hint");
    h.textContent = msg || "";
    h.hidden = !msg;
  }
  /** Replace pasted text with the link inside it. Returns the link (or the trimmed text). */
  function useLinkFrom(text) {
    const raw = (text || "").trim();
    const link = extractLink(raw);
    if (link && link !== raw) {
      $("src").value = link;
      showPasteHint("We picked the link out of the text you pasted.");
      return link;
    }
    return raw;
  }
  $("src").addEventListener("paste", (e) => {
    const text = e.clipboardData ? e.clipboardData.getData("text") : "";
    const link = extractLink(text);
    if (link && link !== text.trim()) {
      e.preventDefault();
      useLinkFrom(text);
      showFormError(null);
    }
  });
  $("src").addEventListener("input", () => showPasteHint(null));
  // ---- "Save slides as": PDF / PowerPoint / Both, remembered on this device
  const FORMAT_KEY = "slidepull.format";
  function chosenFormat() {
    const v = (document.querySelector('input[name="save-as"]:checked') || {}).value;
    return ["pdf", "pptx", "both"].includes(v) ? v : "pdf";
  }
  function chosenFormats() { const v = chosenFormat(); return v === "both" ? ["pdf", "pptx"] : [v]; }
  (function restoreFormat() {
    let saved = "pdf";
    try { saved = localStorage.getItem(FORMAT_KEY) || "pdf"; } catch (e) { /* private mode */ }
    const radio = document.querySelector(`input[name="save-as"][value="${saved}"]`);
    if (radio) radio.checked = true;
  })();
  for (const r of document.querySelectorAll('input[name="save-as"]')) {
    r.addEventListener("change", () => { try { localStorage.setItem(FORMAT_KEY, chosenFormat()); } catch (e) { /* ignore */ } });
  }
  $("needs-login").addEventListener("change", () => {
    const on = $("needs-login").checked;
    $("login-box").hidden = !on;
    $("needs-login").setAttribute("aria-expanded", String(on));
    if (on) $("headers").focus();
  });

  box.addEventListener("submit", async (e) => {
    e.preventDefault();
    showFormError(null);
    const skip = $("video-only").checked;
    if (home.file) return startUpload(home.file, skip);
    const url = useLinkFrom($("src").value);
    if (!url) { showFormError("Paste the link to your recording first, or choose a video file."); $("src").focus(); return; }
    if (/^blob:/i.test(url)) {
      showFormError("That's a link only your browser can open. See “Where do I find the link?” below to copy the video's real link.");
      return;
    }
    if (!/^https?:\/\//i.test(url)) { showFormError("That doesn't look like a link. Paste the whole link (it starts with https://), or choose a video file."); $("src").focus(); return; }
    setBusy(true);
    try {
      const body = { url, skip_slides: skip, export_formats: chosenFormats() };
      const headers = $("needs-login").checked ? $("headers").value.trim() : "";
      if (headers) body.headers = headers;
      const res = await api("/api/jobs", { method: "POST", json: body });
      followHomeJob(res.id);
    } catch (err) {
      showFormError(err.message);
    } finally { setBusy(false); }
  });

  function startUpload(file, skip) {
    const limitMb = window.SlidePullUploadLimitMb || 0;  // set on hosts with an upload cap
    if (limitMb && file.size > limitMb * 1024 * 1024) {
      showFormError(`This file is over ${limitMb} MB, which is too big to upload here. Paste the recording's link instead, or use the SlidePull app on your computer.`);
      return;
    }
    const fd = new FormData();
    fd.append("file", file, file.name);
    fd.append("skip_slides", skip ? "true" : "false");
    fd.append("export_formats", JSON.stringify(chosenFormats()));
    const base = $("base-url").value.trim();
    if (base) fd.append("base_url", base);
    const xhr = new XMLHttpRequest();
    xhr.open("POST", "/api/jobs");
    xhr.responseType = "json";
    setBusy(true);
    showProgressCard({ title: file.name, meta: fmtBytes(file.size) });
    renderStepper($("home-stepper"), { kind: "upload", source: file.name, skip_slides: skip, status: "queued" }, { uploading: 0 });
    $("progress-msg").textContent = "Uploading your file…";
    $("cancel-btn").onclick = () => { xhr.abort(); };
    xhr.upload.onprogress = (e) => {
      if (!e.lengthComputable) return;
      renderStepper($("home-stepper"), { kind: "upload", source: file.name, skip_slides: skip, status: "queued" },
        { uploading: e.loaded / e.total });
    };
    xhr.onload = () => {
      setBusy(false);
      const data = xhr.response || {};
      if (xhr.status === 202 && data.id) { setFile(null); followHomeJob(data.id); }
      else { hideProgressCard(); showFormError(data.error || `The upload failed (HTTP ${xhr.status}). Please try again.`); }
    };
    xhr.onerror = () => { setBusy(false); hideProgressCard(); showFormError(NET_ERROR); };
    xhr.onabort = () => { setBusy(false); hideProgressCard(); toast("Upload cancelled."); };
    xhr.send(fd);
  }

  function showProgressCard({ title, meta }) {
    $("progress-card").hidden = false;
    $("home-stepper").hidden = false;
    $("progress-msg").hidden = false;
    $("home-summary").hidden = true;
    $("progress-title").textContent = title || "Working on it";
    $("progress-meta").textContent = meta || "";
    $("progress-error").hidden = true;
    $("cancel-btn").hidden = false;
    $("cancel-btn").textContent = "Cancel";
  }
  function hideProgressCard() {
    $("progress-card").hidden = true;
    home.doneId = null;
    stopTiming();
    if (app.stopHome) app.stopHome();
    app.stopHome = null;
    home.jobId = null;
    sessionStorage.removeItem("slidepull.active");
  }

  // ---- the result, first: "37 slides", downloads, "Review slides"
  function jobLinks(job) {
    const r = job.result || {};
    const title = job.title || "recording";
    const formats = job.export_formats || r.export_formats || ["pdf"];
    const primary = formats.length === 1 && formats[0] === "pptx" ? "pptx" : "pdf";
    // The other format is made on first download (server side), so offer it even if it isn't there yet.
    const base = r.pdf_url || r.pptx_url;
    const pdfUrl = r.pdf_url || (base ? base.replace(/slides\.pptx(\?|$)/, "slides.pdf$1") : null);
    const pptxUrl = r.pptx_url || (base ? base.replace(/slides\.pdf(\?|$)/, "slides.pptx$1") : null);
    const links = {
      mp4: withDownload(r.video_url, safeName(title, ".mp4")),
      pdf: pdfUrl ? withDownload(bust(pdfUrl, job.revision), safeName(title, "-slides.pdf")) : null,
      pptx: pptxUrl ? withDownload(bust(pptxUrl, job.revision), safeName(title, "-slides.pptx")) : null,
      zip: r.zip_url ? withDownload(bust(r.zip_url, job.revision), safeName(title, "-slides.zip")) : null,
      primary, both: formats.includes("pdf") && formats.includes("pptx"),
    };
    links.main = links[primary];
    links.other = links[primary === "pdf" ? "pptx" : "pdf"];
    return links;
  }
  const DOC_NAME = { pdf: "PDF", pptx: "PowerPoint" };
  function renderSummary(box, job, opts = {}) {
    const r = job.result || {};
    const n = (r.slides || []).length || r.slide_count || 0;
    const look = (r.slides || []).filter((x) => x.needs_check).length || (r.slides ? 0 : r.needs_check_count || 0);
    const links = jobLinks(job);
    box.textContent = "";
    const big = el("p", { class: "sum-big" });
    if (job.skip_slides && !n) big.append("Video saved");
    else if (!n) big.append("No slides found");
    else big.append(el("strong", { text: String(n) }), ` slide${n === 1 ? "" : "s"}`);
    const lines = el("div", { class: "sum-text" }, big);
    if (n && look) lines.append(el("p", { class: "sum-look", text: `${plural(look, "slide")} ${look === 1 ? "needs" : "need"} a quick look` }));
    else if (!n && !job.skip_slides) lines.append(el("p", { class: "muted", text: "Open the recording to add slides by hand, or run it again with a higher sensitivity." }));
    const acts = el("div", { class: "sum-actions" });
    // On Review the header (PC) / sticky bar (phone) has the main download: show it only once.
    const small = !opts.review;
    const mainName = DOC_NAME[links.primary], otherName = DOC_NAME[links.primary === "pdf" ? "pptx" : "pdf"];
    if (links.main && n && opts.review) acts.append(el("a", { class: "btn-mint sum-primary", href: links.main, download: true }, icon("download", 18), `Download ${mainName}`));
    if (links.other && n && opts.review && links.both) acts.append(el("a", { class: "btn-ghost", href: links.other, download: true, text: `Download ${otherName}` }));
    if (small) acts.append(el("span", { class: "muted sum-also", text: "Also download:" }));
    if (small && links.other && n) acts.append(el("a", { class: "sum-link", href: links.other, download: true,
      text: otherName, "aria-label": `Download ${otherName}` }));
    if (links.zip && n) acts.append(el("a", { class: small ? "sum-link" : "btn-ghost", href: links.zip, download: true,
      text: small ? "Images (ZIP)" : "Download images (ZIP)", "aria-label": "Download images (ZIP)" }));
    if (links.mp4) acts.append(el("a", { class: small ? "sum-link" : (n ? "btn-ghost" : "btn-mint sum-primary"), href: links.mp4,
      download: true, text: small ? "Video (MP4)" : "Download video (MP4)", "aria-label": "Download video (MP4)" }));
    if (opts.review) acts.append(el("a", { class: "btn-ghost", href: `/jobs/${job.id}`, "data-link": true, text: n ? "Review slides" : "Open the recording" }));
    box.append(lines, acts);
    box.hidden = false;
  }

  // ---- calm timing line under the progress title: length · elapsed · time left
  const timing = { job: null, elapsed: null, at: 0, eta: null, etaAt: 0, timer: null };
  function timingText(job) {
    const bits = [];
    const len = job.media_duration || (job.result && job.result.duration);
    if (len) bits.push(`${fmtTime(len)} recording`);
    if (timing.elapsed !== null && job.status === "running") {
      const el = timing.elapsed + (performance.now() - timing.at) / 1000;
      bits.push(`${fmtTime(el)} so far`);
    }
    if (job.status === "running" && job.stage === "convert" && timing.eta !== null) {
      const left = Math.max(0, timing.eta - (performance.now() - timing.etaAt) / 1000);
      bits.push(aboutLeft(left));
    }
    if (job.status === "queued") bits.push("waiting for a free slot");
    return bits.join(" · ");
  }
  function trackTiming(job, target) {
    timing.job = job;
    if (typeof job.elapsed === "number") { timing.elapsed = job.elapsed; timing.at = performance.now(); }
    else timing.elapsed = null;
    const p = job.stage_progress || 0, se = job.stage_elapsed;
    if (job.status === "running" && job.stage === "convert" && p >= 0.02 && typeof se === "number" && se >= 3) {
      const est = se * (1 - p) / p;
      const cur = timing.eta === null ? null : timing.eta - (performance.now() - timing.etaAt) / 1000;
      // smooth: blend with the running estimate so the number doesn't jump around
      timing.eta = cur === null ? est : 0.7 * cur + 0.3 * est;
      timing.etaAt = performance.now();
    } else if (job.stage !== "convert") timing.eta = null;
    clearInterval(timing.timer);
    const paint = () => { const t = $(target); if (t && timing.job) t.textContent = timingText(timing.job); };
    paint();
    if (!TERMINAL.includes(job.status)) timing.timer = setInterval(paint, 1000);
  }
  function stopTiming() { clearInterval(timing.timer); timing.job = null; timing.eta = null; }

  function followHomeJob(id, resuming = false) {
    if (app.stopHome) app.stopHome();
    stopTiming();
    home.jobId = id;
    sessionStorage.setItem("slidepull.active", id);
    showProgressCard({ title: "Starting…" });
    $("cancel-btn").onclick = async () => {
      try { await api(`/api/jobs/${id}`, { method: "DELETE" }); } catch (e) { /* already gone */ }
      hideProgressCard(); toast("Cancelled."); loadRecent();
    };
    if (!resuming) $("progress-card").scrollIntoView({ behavior: "smooth", block: "nearest" });
    app.stopHome = watchJob(id, (job) => {
      if (home.jobId !== id) return;
      $("progress-title").textContent = job.title || "Working on it";
      trackTiming(job, "progress-meta");
      document.title = TERMINAL.includes(job.status) ? "SlidePull · Webinar recording to slides"
        : `${Math.round((job.progress || 0) * 100)}% · ${job.title || "Working"} · SlidePull`;
      renderStepper($("home-stepper"), job);
      $("progress-msg").textContent = job.status === "failed" ? "" : (job.message || "");
      if (job.status === "done") {
        sessionStorage.removeItem("slidepull.active");
        home.jobId = null;
        // the result first: how many slides, and the downloads
        $("home-stepper").hidden = true;
        $("progress-msg").hidden = true;
        $("progress-meta").textContent = "";
        home.doneId = id;
        renderSummary($("home-summary"), job, { review: true });
        $("cancel-btn").textContent = "Close";
        $("cancel-btn").onclick = () => hideProgressCard();
        loadRecent();
      } else if (job.status === "failed") {
        sessionStorage.removeItem("slidepull.active");
        const err = $("progress-error");
        err.textContent = "";
        err.append(el("span", { text: job.error || "Something went wrong." }),
          el("button", { type: "button", class: "btn-outline small", text: "Try again",
            onclick: () => { hideProgressCard(); $("src").focus(); } }));
        err.hidden = false;
        $("cancel-btn").textContent = "Dismiss";
        $("cancel-btn").onclick = () => hideProgressCard();
        loadRecent();
      }
    }, () => { if (resuming) hideProgressCard(); });
  }

  // The finished job's result card may be stale after a visit to Review (renamed, slides kept or
  // removed): ask the server again whenever Home is shown.
  async function refreshDoneSummary() {
    const id = home.doneId;
    if (!id || $("progress-card").hidden) return;
    let job;
    try { job = await api(`/api/jobs/${encodeURIComponent(id)}`); }
    catch (e) { if (e.status === 404) hideProgressCard(); return; }
    if (home.doneId !== id || job.status !== "done") return;
    $("progress-title").textContent = job.title || "Recording";
    renderSummary($("home-summary"), job, { review: true });
  }

  // ---- "Use on your phone" (only answered for this computer; phones get 403 and see nothing)
  let phoneLoaded = false;
  async function loadPhoneCard() {
    if (phoneLoaded) return;
    let info;
    try { info = await api("/api/phone-link"); } catch (e) { return; }
    phoneLoaded = true;
    const card = $("phone-card"), links = $("phone-links"), qr = $("phone-qr");
    links.textContent = "";
    $("phone-cli").hidden = !info.command;
    if (info.command) $("phone-cmd").textContent = info.command;
    $("phone-msg").textContent = info.message || (info.urls.length > 1
      ? "Open one of these links on your phone (same Wi-Fi as this computer), or scan the code:"
      : "Open this link on your phone (same Wi-Fi as this computer), or scan the code:");
    for (const u of info.urls || []) links.append(el("code", { class: "phone-url", text: u }));
    $("phone-tip").hidden = !(info.urls || []).length;
    $("phone-note").hidden = !(info.urls || []).length;
    if (info.qr_svg) {
      qr.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(info.qr_svg)}`;
      qr.hidden = false;
    } else qr.hidden = true;
    card.hidden = false;
  }

  // ---- recent jobs
  async function loadRecent() {
    clearTimeout(app.recentTimer);
    let jobs = [];
    try { jobs = await api("/api/jobs"); } catch (e) { return; }
    if (app.route !== "home") return;
    const list = $("recent-list");
    list.textContent = "";
    $("recent-empty").hidden = jobs.length > 0;
    for (const job of jobs) list.append(recentItem(job));
    if (jobs.some((j) => !TERMINAL.includes(j.status))) app.recentTimer = setTimeout(loadRecent, 3000);
  }

  function recentMeta(job) {
    const r = job.result || {};
    if (job.status === "failed") return [el("span", { class: "warn", text: "Failed: " }), (job.error || "").slice(0, 120)];
    if (job.status === "queued") return ["Waiting to start…"];
    if (job.status === "running") return [`${LABELS[job.stage] ? stageLabel(job, job.stage).active : "Working"} · ${Math.round((job.progress || 0) * 100)}%`];
    const bits = [];
    if (r.duration) bits.push(fmtTime(r.duration));
    if (job.skip_slides && !r.slide_count) bits.push("video only");
    else bits.push(plural(r.slide_count || 0, "slide"));
    const parts = [bits.join(" · ")];
    if (r.needs_check_count) parts.push(" · ", el("span", { class: "warn", text: `${r.needs_check_count} need${r.needs_check_count === 1 ? "s" : ""} a look` }));
    return parts;
  }

  function recentItem(job) {
    const r = job.result || {};
    const thumb = el("span", { class: `recent-thumb${job.status === "failed" ? " failed" : ""}`, "aria-hidden": "true" });
    if (r.thumb_url) thumb.append(el("img", { src: bust(r.thumb_url, job.revision), alt: "", loading: "lazy" }));
    else thumb.append(el("span", { class: "t1" }), el("span", { class: "t2" }));
    const link = el("a", { class: "recent-link", href: `/jobs/${job.id}`, "data-link": true },
      thumb,
      el("span", { class: "recent-text" },
        el("span", { class: "recent-title", text: job.title || "Recording" }),
        el("span", { class: "recent-meta" }, ...recentMeta(job))),
      el("span", { class: "recent-chev" }, icon("right", 18)));
    const del = el("button", { type: "button", class: "icon-btn recent-del", "aria-label": `Delete ${job.title || "this job"}`,
      onclick: async () => {
        if (!confirm(`Delete “${job.title || "this job"}” and its files?`)) return;
        try { await api(`/api/jobs/${job.id}`, { method: "DELETE" }); toast("Deleted."); }
        catch (e) { toast(e.message, { error: true }); }
        if (home.jobId === job.id) hideProgressCard();
        loadRecent();
      } }, icon("trash", 18));
    return el("li", { class: "recent-item" }, link, del);
  }

  // ======================================================================
  // Review
  // ======================================================================
  const rv = {
    id: null, job: null, slides: [], filter: "all", cur: -1, duration: 0, videoSrc: null,
    busy: false, raf: null, removed: null,
  };
  const video = $("video");

  function leaveReview() {
    if (app.route !== "home") stopTiming();
    if (app.stopReview) app.stopReview();
    app.stopReview = null;
    if (!video.paused) video.pause();
    cancelAnimationFrame(rv.raf);
  }

  async function showReview(id) {
    app.route = "review";
    if (app.stopHome) { app.stopHome(); app.stopHome = null; }
    clearTimeout(app.recentTimer);
    leaveReview();
    document.body.classList.add("dark");
    $("home").hidden = true;
    $("review").hidden = false;
    window.scrollTo(0, 0);
    if (rv.id !== id) {
      rv.id = id; rv.job = null; rv.slides = []; rv.cur = -1; rv.filter = "all"; rv.videoSrc = null;
      video.removeAttribute("src"); video.load();
      $("rv-title").textContent = "Loading…";
      $("rv-title").disabled = true;
      $("rv-sub").textContent = "";
      $("rv-check-chip").hidden = true;
    }
    setActionsEnabled(false);
    let job;
    try {
      job = await api(`/api/jobs/${encodeURIComponent(id)}`);
    } catch (e) {
      if (app.route !== "review" || rv.id !== id) return;
      return showReviewState(e.status === 404 ? "notfound" : "error", null, e.message);
    }
    if (app.route !== "review" || rv.id !== id) return;
    applyJob(job);
    if (!TERMINAL.includes(job.status)) followReviewJob(id);
  }

  function followReviewJob(id) {
    if (app.stopReview) app.stopReview();
    app.stopReview = watchJob(id, (job) => {
      if (rv.id !== id || app.route !== "review") return;
      applyJob(job);
    }, () => showReviewState("notfound"));
  }

  function setActionsEnabled(on) {
    $("rv-more-btn").disabled = !on;
  }

  function applyJob(job) {
    const prevStatus = rv.job ? rv.job.status : null;
    const redetecting = rv.redetecting;
    rv.job = job;
    document.title = `${job.title || "Recording"} · SlidePull Studio`;
    $("rv-title").textContent = job.title || "Recording";
    $("rv-title").disabled = false;
    const hasResult = !!job.result;
    if (!hasResult) {
      if (job.status === "failed") return showReviewState("failed", job);
      return showReviewState("running", job);
    }
    // A finished job (possibly being re-detected)
    if (redetecting) {
      renderRedetectStatus(job);
      if (job.status === "done") {
        rv.redetecting = false;
        renderReview(job);
        toast(`Found ${plural(job.result.slide_count, "slide")}.`);
      } else if (job.status === "failed") {
        rv.redetecting = false;
        renderReview(job);
      }
      return;
    }
    if (job.status === "running" || job.status === "queued") {
      // opened while a re-detect runs: show results, with the status in the rail
      rv.redetecting = true;
      renderReview(job);
      renderRedetectStatus(job);
      if (!app.stopReview) followReviewJob(job.id);
      return;
    }
    renderReview(job);
    if (prevStatus && prevStatus !== "done" && job.status === "done") toast(`Done: ${plural(job.result.slide_count, "slide")} found.`);
  }

  function showReviewState(kind, job, message) {
    $("rv-body").hidden = true;
    $("bottom-bar").hidden = true;
    document.body.classList.remove("has-bottom-bar");
    $("rv-state").hidden = false;
    $("rv-check-chip").hidden = true;
    const actions = $("rv-state-actions");
    actions.textContent = "";
    const msg = $("rv-state-msg");
    msg.classList.remove("error");
    const stepper = $("rv-stepper");
    stepper.hidden = !job;
    const homeBtn = el("a", { href: "/", "data-link": true, class: "btn-mint", text: "Back to home" });
    if (kind === "notfound") {
      $("rv-title").textContent = "Not found";
      $("rv-state-title").textContent = "We couldn't find that job";
      msg.textContent = "It may have been deleted, or the link is incomplete.";
      actions.append(homeBtn);
      document.title = "Not found · SlidePull";
    } else if (kind === "error") {
      $("rv-state-title").textContent = "Something went wrong";
      msg.textContent = message || NET_ERROR;
      actions.append(el("button", { type: "button", class: "btn-mint", text: "Try again", onclick: () => showReview(rv.id) }), homeBtn);
    } else if (kind === "failed") {
      $("rv-state-title").textContent = "This one didn't work";
      renderStepper(stepper, job);
      msg.textContent = job.error || "Something went wrong.";
      msg.classList.add("error");
      actions.append(homeBtn);
    } else {
      $("rv-state-title").textContent = job.status === "queued" ? "Waiting to start…" : "Working on it";
      renderStepper(stepper, job);
      msg.textContent = job.message || "";
      trackTiming(job, "rv-state-timing");
      $("rv-sub").textContent = "";
      actions.append(el("a", { href: "/", "data-link": true, class: "btn-ghost", text: "Back to home (it keeps running)" }));
    }
  }

  function renderReview(job) {
    const r = job.result;
    rv.slides = (r.slides || []).slice().sort((a, b) => a.start - b.start || a.index - b.index);
    rv.duration = r.duration || video.duration || 0;
    $("rv-state").hidden = true;
    $("rv-body").hidden = false;
    $("bottom-bar").hidden = false;
    document.body.classList.add("has-bottom-bar");
    setActionsEnabled(true);

    const n = rv.slides.length;
    const toCheck = rv.slides.filter((s) => s.needs_check).length;
    $("rv-sub").textContent = `${plural(n, "slide")} · ${fmtTime(rv.duration)}`;
    const chip = $("rv-check-chip");
    chip.hidden = !toCheck;
    chip.textContent = `${toCheck} need${toCheck === 1 ? "s" : ""} a look`;

    // downloads: PDF first, the rest in "More"
    const links = jobLinks(job);
    $("rv-mp4").href = links.mp4;
    for (const [ids, url] of [[["rv-pdf", "bb-pdf"], n ? links.main : null], [["rv-more-pdf"], n ? links.pdf : null],
      [["rv-more-pptx"], n ? links.pptx : null], [["rv-zip"], n ? links.zip : null]]) {
      for (const id of ids) {
        const a = $(id);
        if (url) { a.href = url; a.removeAttribute("aria-disabled"); a.removeAttribute("tabindex"); }
        else { a.removeAttribute("href"); a.setAttribute("aria-disabled", "true"); a.setAttribute("tabindex", "-1"); }
      }
    }
    const mainName = DOC_NAME[links.primary];
    $("rv-pdf").textContent = `Download ${mainName}`;
    $("bb-pdf").textContent = n ? `Download ${mainName} (${plural(n, "slide")})` : "No slides yet";
    renderSummary($("rv-summary"), job);

    // video
    if (rv.videoSrc !== r.video_url) {
      rv.videoSrc = r.video_url;
      video.src = r.video_url;
    }
    $("time-total").textContent = fmtTime(rv.duration);

    // settings
    const sens = job.options && typeof job.options.sensitivity === "number" ? job.options.sensitivity : 0.5;
    $("sens").value = String(Math.round(sens * 100));
    setSensText();

    // rail
    $("rail-count").textContent = `${n} found`;
    $("f-all").textContent = `All (${n})`;
    $("f-check").textContent = `Needs a look (${toCheck})`;
    if (rv.filter === "check" && !toCheck) rv.filter = "all";
    // nothing flagged: no filter, no "Keep all", no amber legend
    $("filter").hidden = !toCheck;
    $("mark-all-btn").hidden = !toCheck;
    $("tl-check-legend").hidden = !toCheck;
    $("mark-all-btn").textContent = `Keep all (${toCheck})`;
    setFilterButtons();
    renderTimeline();
    renderList();
    renderMasks();
    rv.cur = -1;
    updateCurrent(true);
  }

  // ---- timeline
  function renderTimeline() {
    const d = rv.duration || 1;
    const labels = $("tl-labels");
    labels.textContent = "";
    for (const f of [0, 0.25, 0.5, 0.75, 1]) {
      const s = el("span", { text: fmtTime(d * f) });
      s.style.left = `${f * 100}%`;
      labels.append(s);
    }
    const spans = $("tl-spans"), marks = $("tl-marks");
    spans.textContent = ""; marks.textContent = "";
    rv.slides.forEach((s, i) => {
      const left = (s.start / d) * 100;
      const width = Math.max(0, ((s.end || d) - s.start) / d * 100);
      const span = el("div", { class: `tl-span${i % 2 ? " alt" : ""}`, "data-i": String(i) });
      span.style.left = `${left}%`; span.style.width = `${width}%`;
      spans.append(span);
      const mark = el("button", {
        type: "button", class: `tl-mark${s.needs_check ? " check" : ""}`, "data-i": String(i), "data-testid": "timeline-marker",
        "aria-label": `Go to slide ${s.index} at ${fmtTime(s.start)}${s.needs_check ? " (needs a look)" : ""}`,
        onclick: (e) => { e.stopPropagation(); goTo(i); },
      }, el("span", { class: "n", text: String(s.index), "aria-hidden": "true" }));
      mark.style.left = `${left}%`;
      marks.append(mark);
    });
    thinLabels();
    const note = maskNote(rv.job.result.motion_boxes || []);
    $("tl-mask-note").hidden = !note;
    $("tl-mask-note").textContent = note;
    $("show-masks-wrap").hidden = !note;
  }
  /** Slide numbers on the timeline: hide the ones that would run into the previous label. */
  function thinLabels() {
    const width = $("tl-track").getBoundingClientRect().width;
    const d = rv.duration || 1;
    let last = -Infinity;
    for (const m of document.querySelectorAll(".tl-mark")) {
      const s = rv.slides[Number(m.dataset.i)];
      const x = s ? (s.start / d) * width : 0;
      const room = x - last >= 26;
      m.classList.toggle("no-n", !room);
      if (room) last = x;
    }
  }
  $("tl-track").addEventListener("click", (e) => {
    if (e.target.closest(".tl-mark")) return;
    const rect = $("tl-track").getBoundingClientRect();
    const f = Math.min(1, Math.max(0, (e.clientX - rect.left) / rect.width));
    if (rv.duration) seek(f * rv.duration);
  });

  // ---- slide list
  function setFilterButtons() {
    $("f-all").setAttribute("aria-pressed", String(rv.filter === "all"));
    $("f-check").setAttribute("aria-pressed", String(rv.filter === "check"));
  }
  $("f-all").addEventListener("click", () => { rv.filter = "all"; setFilterButtons(); renderList(); markCurrent(); });
  $("f-check").addEventListener("click", () => { rv.filter = "check"; setFilterButtons(); renderList(); markCurrent(); });

  function renderList() {
    const list = $("slide-list");
    list.textContent = "";
    const rev = rv.job ? rv.job.revision : 0;
    const shown = rv.slides.map((s, i) => [s, i]).filter(([s]) => rv.filter === "all" || s.needs_check);
    for (const [s, i] of shown) {
      const chips = el("span", { class: "slide-chips" });
      if (s.needs_check) chips.append(el("span", { class: "chip-amber" },
        el("span", { class: "chip-long", text: "Needs a look" }), el("span", { class: "chip-short", text: "Look" })));
      if (s.manual) chips.append(el("span", { class: "chip-mint", text: "Added" }));
      const img = el("img", { class: "slide-thumb", alt: "", loading: i < 12 ? "eager" : "lazy", decoding: "async" });
      if (s.image_url) img.src = bust(s.image_url, rev);
      const btn = el("button", {
        type: "button", class: "slide-btn", "data-i": String(i),
        "aria-label": `Slide ${s.index}, ${fmtTime(s.start)}${s.needs_check ? ", needs a look" : ""}${s.manual ? ", added by you" : ""}`,
        onclick: () => goTo(i),
      },
        el("span", { class: "slide-num", text: String(s.index), "aria-hidden": "true" }),
        img,
        el("span", { class: "slide-text", "aria-hidden": "true" },
          el("span", { class: "slide-name", text: `Slide ${s.index}` }),
          el("span", { class: "slide-time" },
            el("b", { class: `ph${s.needs_check ? " check" : ""}`, text: String(s.index) }),
            el("span", { class: "ph", text: " · " }),
            fmtTime(s.start))),
        chips);
      const li = el("li", { class: "slide-item", "data-testid": "slide-item" }, btn);
      list.append(li);
    }
    const empty = $("slides-empty");
    if (!rv.slides.length) {
      empty.hidden = false;
      empty.textContent = rv.job && rv.job.skip_slides
        ? "Only the video was saved. Open Advanced and press Run again to find the slides, or add them by hand."
        : "No slides found. Add slides by hand, or open Advanced and run it again with a higher sensitivity.";
    } else if (!shown.length) {
      empty.hidden = false; empty.textContent = "Nothing needs a look.";
    } else empty.hidden = true;
  }

  // ---- current slide tracking
  function slideIndexAt(t) {
    let idx = -1;
    for (let i = 0; i < rv.slides.length; i++) {
      if (rv.slides[i].start <= t + 0.05) idx = i; else break;
    }
    return rv.slides.length ? Math.max(0, idx) : -1;
  }
  function inFullFrame(t) {
    const spans = (rv.job && rv.job.result && rv.job.result.full_frame_spans) || [];
    return spans.some(([a, b]) => t >= a - 0.05 && t < b);
  }
  function updatePlayhead() {
    const t = video.currentTime || 0;
    $("mask-layer").hidden = !(rv.showMasks || rv.peekMasks) || inFullFrame(t);
    const d = rv.duration || video.duration || 1;
    $("tl-playhead").style.left = `${Math.min(100, (t / d) * 100)}%`;
    $("time-cur").textContent = fmtTime(t);
    for (const n of document.querySelectorAll(".add-time")) n.textContent = fmtTime(t);
  }
  function updateCurrent(force = false) {
    updatePlayhead();
    const idx = slideIndexAt(video.currentTime || 0);
    if (idx === rv.cur && !force) return;
    rv.cur = idx;
    markCurrent();
  }
  function markCurrent() {
    const idx = rv.cur;
    const s = rv.slides[idx];
    for (const m of document.querySelectorAll(".tl-mark")) m.classList.toggle("cur", Number(m.dataset.i) === idx);
    for (const m of document.querySelectorAll(".tl-span")) m.classList.toggle("cur", Number(m.dataset.i) === idx);
    let curBtn = null;
    for (const b of document.querySelectorAll(".slide-btn")) {
      const on = Number(b.dataset.i) === idx;
      if (on) { b.setAttribute("aria-current", "true"); curBtn = b; } else b.removeAttribute("aria-current");
    }
    if (curBtn) scrollIntoList(curBtn);
    const badge = $("player-badge");
    badge.hidden = !s;
    if (s) badge.textContent = `Slide ${s.index} · ${fmtTime(s.start)}`;
    $("cur-label").textContent = s ? `Slide ${s.index} · ${fmtTime(s.start)}` : "No slide here yet";
    const flagged = !!(s && s.needs_check);
    $("check-note").hidden = !flagged;
    if (flagged) {
      const why = s.check_reason === "brief" ? "This slide was only on screen for a moment."
        : s.check_reason === "similar" ? "This looks a lot like the slide before."
        : "Not sure this is a new slide.";
      $("check-text").textContent = "";
      $("check-text").append(el("strong", { text: why }), " Keep it as its own slide?");
    }
    // a flagged slide has its own Keep it / Remove it: no second Remove button
    for (const id of ["remove-btn", "remove-btn-m"]) $(id).hidden = flagged;
    $("cur-card").classList.toggle("flagged", flagged);
    for (const id of ["keep-btn", "drop-btn"]) $(id).disabled = rv.busy || rv.redetecting;
    for (const id of ["remove-btn", "remove-btn-m"]) $(id).disabled = !s || rv.busy || rv.redetecting;
    for (const id of ["add-btn", "add-btn-m"]) $(id).disabled = rv.busy || rv.redetecting;
    $("prev-btn").disabled = !s || idx <= 0;
    $("next-btn").disabled = !rv.slides.length || idx >= rv.slides.length - 1;
  }
  function scrollIntoList(btn) {
    const list = $("slide-list");
    const item = btn.parentElement;
    if (list.scrollWidth > list.clientWidth + 4 && getComputedStyle(list).flexDirection === "row") {
      const left = item.offsetLeft - list.offsetLeft - 16;
      if (left < list.scrollLeft || left + item.offsetWidth > list.scrollLeft + list.clientWidth)
        list.scrollTo({ left: Math.max(0, left), behavior: "smooth" });
    } else if (list.scrollHeight > list.clientHeight + 4) {
      const top = item.offsetTop - list.offsetTop;
      if (top < list.scrollTop || top + item.offsetHeight > list.scrollTop + list.clientHeight)
        list.scrollTo({ top: Math.max(0, top - list.clientHeight / 3), behavior: "smooth" });
    }
  }

  function seek(t) {
    const d = rv.duration || video.duration || 0;
    t = Math.max(0, Math.min(t, d ? d - 0.05 : t));
    try { video.currentTime = t; } catch (e) { /* not loaded yet */ }
    updateCurrent(true);
    if (video.readyState === 0) rv.pendingSeek = t;
  }
  /** A moment safely inside slide ``s``: just after its start (not on the cut, where the
   * previous slide may still show), never past its middle. */
  function insideSlide(s) {
    const end = s.end && s.end > s.start ? s.end : s.start + 2;
    return Math.min(s.start + 0.8, (s.start + end) / 2);
  }
  function goTo(i) {
    const s = rv.slides[i];
    if (!s) return;
    seek(insideSlide(s));
    rv.cur = i;
    markCurrent();
  }
  video.addEventListener("loadedmetadata", () => {
    if (!rv.duration && video.duration) { rv.duration = video.duration; renderTimeline(); }
    if (rv.pendingSeek !== undefined) { video.currentTime = rv.pendingSeek; rv.pendingSeek = undefined; }
    renderMasks();
    updateCurrent(true);
  });
  video.addEventListener("timeupdate", () => updateCurrent());
  video.addEventListener("seeked", () => updateCurrent());
  const tick = () => { updatePlayhead(); if (!video.paused) rv.raf = requestAnimationFrame(tick); };
  video.addEventListener("play", () => { setPlayIcon(true); $("player").classList.add("playing"); cancelAnimationFrame(rv.raf); rv.raf = requestAnimationFrame(tick); });
  video.addEventListener("pause", () => { setPlayIcon(false); $("player").classList.remove("playing"); updateCurrent(); });
  video.addEventListener("ended", () => setPlayIcon(false));
  function setPlayIcon() { /* the video's own controls show play / pause */ }
  function togglePlay() { if (video.paused) video.play().catch(() => {}); else video.pause(); }
  $("prev-btn").addEventListener("click", () => goTo(Math.max(0, rv.cur - 1)));
  $("next-btn").addEventListener("click", () => goTo(Math.min(rv.slides.length - 1, rv.cur + 1)));

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { closeMenus(); return; }
    if (app.route !== "review" || $("rv-body").hidden || e.metaKey || e.ctrlKey || e.altKey) return;
    const t = e.target;
    if (isTyping(t) || (t && t.tagName === "VIDEO")) return;
    if (e.key === "ArrowLeft") { e.preventDefault(); goTo(Math.max(0, rv.cur - 1)); }
    else if (e.key === "ArrowRight") { e.preventDefault(); goTo(Math.min(rv.slides.length - 1, rv.cur + 1)); }
    else if (e.key === " " || e.code === "Space") {
      if (t && t.closest && t.closest("button, a, summary, [role=menuitem]")) return;
      e.preventDefault(); togglePlay();
    }
  });

  // ---- the ignored areas are drawn on the video only on request: hover / tap the note, or the
  //      "Show ignored areas" switch in Advanced
  rv.showMasks = false; rv.peekMasks = false;
  function paintMasks() { $("mask-layer").hidden = !(rv.showMasks || rv.peekMasks) || inFullFrame(video.currentTime || 0); }
  $("tl-mask-note").addEventListener("mouseenter", () => { rv.peekMasks = true; paintMasks(); });
  $("tl-mask-note").addEventListener("mouseleave", () => { rv.peekMasks = false; paintMasks(); });
  $("tl-mask-note").addEventListener("click", () => {
    rv.showMasks = !rv.showMasks;
    $("show-masks").checked = rv.showMasks;
    $("tl-mask-note").setAttribute("aria-pressed", String(rv.showMasks));
    paintMasks();
  });
  $("show-masks").addEventListener("change", () => {
    rv.showMasks = $("show-masks").checked;
    $("tl-mask-note").setAttribute("aria-pressed", String(rv.showMasks));
    paintMasks();
  });

  // ---- plain-words description of what the detector ignored
  function isBand(b) { return b[2] >= 0.9 || b[3] >= 0.9; }
  function placeWords(b) {
    const cx = b[0] + b[2] / 2, cy = b[1] + b[3] / 2;
    const hz = cx < 0.34 ? "left" : cx > 0.66 ? "right" : "";
    const vt = b[3] >= 0.8 ? "" : cy < 0.34 ? "top" : cy > 0.66 ? "bottom" : "";
    if (hz && vt) return `in the ${vt}-${hz} corner`;
    if (hz) return `on the ${hz}`;
    if (vt) return `at the ${vt}`;
    return "in the middle";
  }
  function maskNote(boxes) {
    if (!boxes.length) return "";
    const top = boxes.some((b) => b[1] <= 0.01 && b[2] >= 0.9), bottom = boxes.some((b) => b[1] + b[3] >= 0.99 && b[2] >= 0.9);
    if (top && bottom) {
      return "Only the slide area is used to find slides: the speaker video and the moving background around it are ignored.";
    }
    const biggest = boxes.slice().sort((a, b) => b[2] * b[3] - a[2] * a[3])[0];
    const where = placeWords(biggest);
    return boxes.length === 1
      ? `Speaker video ${where} is ignored when finding slides.`
      : `Moving areas, like the speaker video ${where}, are ignored when finding slides.`;
  }

  // ---- masked webcam overlay
  function renderMasks() {
    const layer = $("mask-layer");
    layer.textContent = "";
    const r = rv.job && rv.job.result;
    if (!r || !(r.motion_boxes || []).length) return;
    const vw = video.videoWidth || r.width || 16, vh = video.videoHeight || r.height || 9;
    const box = $("player").getBoundingClientRect();
    if (!box.width || !box.height) return;
    const scale = Math.min(box.width / vw, box.height / vh);
    const cw = vw * scale, ch = vh * scale, ox = (box.width - cw) / 2, oy = (box.height - ch) / 2;
    const crop = rv.job.options && rv.job.options.crop;
    const framing = r.motion_boxes.length >= 3 && r.motion_boxes.some((b) => b[1] <= 0.01 && b[2] >= 0.9)
      && r.motion_boxes.some((b) => b[1] + b[3] >= 0.99 && b[2] >= 0.9);
    const biggest = r.motion_boxes.slice().sort((a, b) => b[2] * b[3] - a[2] * a[3])[0];
    for (const b of r.motion_boxes) {
      const [bx, by, bw, bh] = b;
      let x = bx, y = by, w = bw, h = bh;
      if (crop) { x = crop[0] + bx * crop[2]; y = crop[1] + by * crop[3]; w = bw * crop[2]; h = bh * crop[3]; }
      let label = box.width < 500 || isBand(b) || bw * bh > 0.3 ? "Ignored" : "Speaker video · ignored";
      if (framing) label = b === biggest ? "Ignored" : null;
      const m = el("div", { class: "mask-box" }, label ? el("span", { text: label }) : null);
      Object.assign(m.style, { left: `${ox + x * cw}px`, top: `${oy + y * ch}px`, width: `${w * cw}px`, height: `${h * ch}px` });
      layer.append(m);
    }
  }
  let resizeTimer = null;
  window.addEventListener("resize", () => { clearTimeout(resizeTimer); resizeTimer = setTimeout(() => { if (app.route === "review" && rv.job && rv.job.result) { renderMasks(); thinLabels(); const n = rv.slides.filter((s) => s.needs_check).length; void n; } }, 150); });

  // ---- rename: click the title, Enter / leaving the field saves, Esc cancels
  $("rv-title").addEventListener("click", () => {
    if ($("rv-title-input")) return;
    if (!rv.job) return;  // the title button stays disabled until the recording has loaded
    const btn = $("rv-title"), old = rv.job.title || "";
    const input = el("input", { id: "rv-title-input", class: "title-input", type: "text", maxlength: "120",
      "aria-label": "Name of this recording", value: old });
    btn.hidden = true;
    btn.after(input);
    input.focus(); input.select();
    let done = false;
    const finish = async (save) => {
      if (done) return;
      done = true;
      const name = input.value.trim();
      input.remove(); btn.hidden = false; btn.focus();
      if (!save || !name || name === old) return;
      try {
        const job = await api(`/api/jobs/${rv.id}`, { method: "PATCH", json: { title: name } });
        rv.job.title = job.title;
        btn.textContent = job.title;
        document.title = `${job.title} · SlidePull Studio`;
        renderSummary($("rv-summary"), rv.job);
        const links = jobLinks(rv.job);
        if (rv.slides.length && links.main) for (const id of ["rv-pdf", "bb-pdf"]) $(id).href = links.main;
        if (rv.slides.length && links.pdf) $("rv-more-pdf").href = links.pdf;
        if (rv.slides.length && links.pptx) $("rv-more-pptx").href = links.pptx;
        if (rv.slides.length && links.zip) $("rv-zip").href = links.zip;
        $("rv-mp4").href = links.mp4;
        toast("Renamed.");
      } catch (e) { toast(e.message, { error: true }); }
    };
    input.addEventListener("keydown", (e) => {
      if (e.key === "Enter") { e.preventDefault(); finish(true); }
      else if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); finish(false); }
    });
    input.addEventListener("blur", () => finish(true));
  });

  // ---- edits
  async function editSlides(body, doneMsg, undo) {
    if (rv.busy) return;
    rv.busy = true; markCurrent();
    try {
      const job = await api(`/api/jobs/${rv.id}/slides`, { method: "POST", json: body });
      const t = video.currentTime;
      rv.job = job;
      renderReview(job);
      seekQuiet(t);
      toast(doneMsg, undo ? { action: "Undo", onAction: undo } : {});
    } catch (e) {
      toast(e.message, { error: true });
    } finally { rv.busy = false; markCurrent(); }
  }
  function seekQuiet(t) { try { video.currentTime = t; } catch (e) { /* ignore */ } updateCurrent(true); }
  function addHere() {
    const t = Math.round((video.currentTime || 0) * 100) / 100;
    editSlides({ add: [t] }, `Added a slide at ${fmtTime(t)}.`);
  }
  function removeCurrent() {
    const s = rv.slides[rv.cur];
    if (!s) return;
    const start = s.start;
    editSlides({ remove: [s.index] }, `Removed slide ${s.index}.`, () => editSlides({ add: [start] }, `Slide put back at ${fmtTime(start)}.`));
  }
  function confirmSlides(indices) {
    if (!indices.length) return;
    const body = indices === "all" ? { confirm_all: true } : { confirm: indices };
    const msg = indices === "all" ? "Kept all of them." : `Kept slide ${indices[0]}.`;
    editSlides(body, msg);
  }
  function confirmCurrent() { const s = rv.slides[rv.cur]; if (s && s.needs_check) confirmSlides([s.index]); }
  $("keep-btn").addEventListener("click", confirmCurrent);
  $("drop-btn").addEventListener("click", () => removeCurrent());
  $("mark-all-btn").addEventListener("click", () => confirmSlides("all"));
  for (const id of ["add-btn", "add-btn-m"]) $(id).addEventListener("click", addHere);
  for (const id of ["remove-btn", "remove-btn-m"]) $(id).addEventListener("click", removeCurrent);

  // ---- detection settings / re-detect
  function setSensText() {
    $("sens").setAttribute("aria-valuetext", `${$("sens").value} percent (higher finds more slides)`);
  }
  $("sens").addEventListener("input", setSensText);
  $("redetect-btn").addEventListener("click", async () => {
    if (rv.redetecting) return;
    const manual = rv.slides.some((s) => s.manual);
    if (manual && !confirm("Running it again replaces the slides you added or removed by hand. Continue?")) return;
    const sensitivity = Number($("sens").value) / 100;
    try {
      await api(`/api/jobs/${rv.id}/redetect`, { method: "POST", json: { options: { sensitivity } } });
      rv.redetecting = true;
      markCurrent();
      renderRedetectStatus({ status: "queued", stage: "detect", stage_progress: 0, message: "Waiting to start…" });
      followReviewJob(rv.id);
    } catch (e) {
      toast(e.message, { error: true });
    }
  });
  function renderRedetectStatus(job) {
    const box = $("redetect-status");
    $("redetect-btn").disabled = job.status === "running" || job.status === "queued";
    box.classList.toggle("error", job.status === "failed");
    if (job.status === "done") { box.hidden = true; $("redetect-btn").disabled = false; return; }
    box.hidden = false;
    box.textContent = "";
    if (job.status === "failed") {
      box.append(el("span", { text: job.error || "That didn't work. Try again." }));
      $("redetect-btn").disabled = false;
      return;
    }
    const pct = job.stage === "export" ? 0.75 + 0.25 * (job.stage_progress || 0) : 0.75 * (job.stage_progress || 0);
    const bar = el("div", { class: "bar", role: "progressbar", "aria-label": "Finding the slides again", "aria-valuemin": "0",
      "aria-valuemax": "100", "aria-valuenow": String(Math.round(pct * 100)) });
    const fill = el("i"); fill.style.width = `${Math.round(pct * 100)}%`; bar.append(fill);
    box.append(el("span", { text: `${job.stage === "export" ? exportLabels(job).active : "Finding the slides again"}… ${Math.round(pct * 100)}%` }), bar);
  }

  // ---- menus
  function closeMenus(except) {
    for (const [btn, menu] of MENUS) {
      if (menu === except) continue;
      $(menu).hidden = true;
      $(btn).setAttribute("aria-expanded", "false");
    }
  }
  const MENUS = [["rv-more-btn", "rv-more-menu"]];
  for (const [btn, menu] of MENUS) {
    $(btn).addEventListener("click", (e) => {
      e.stopPropagation();
      const open = $(menu).hidden;
      closeMenus(menu);
      $(menu).hidden = !open;
      $(btn).setAttribute("aria-expanded", String(open));
      if (open) { const first = $(menu).querySelector("a[href], button"); if (first) first.focus(); }
    });
    $(menu).addEventListener("click", (e) => { if (e.target.closest("a, button")) setTimeout(closeMenus, 0); });
    $(menu).addEventListener("keydown", (e) => {
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      e.preventDefault();
      const items = Array.from($(menu).querySelectorAll("a[href], button"));
      const i = items.indexOf(document.activeElement);
      const next = items[(i + (e.key === "ArrowDown" ? 1 : -1) + items.length) % items.length];
      if (next) next.focus();
    });
  }
  document.addEventListener("click", (e) => { if (!e.target.closest(".menu-wrap")) closeMenus(); });

  $("rv-delete").addEventListener("click", async () => {
    if (!rv.job || !confirm(`Delete “${rv.job.title || "this job"}” and all its files?`)) return;
    try { await api(`/api/jobs/${rv.id}`, { method: "DELETE" }); } catch (e) { /* already gone */ }
    rv.id = null;
    navigate("/");
    toast("Deleted.");
  });

  // ------------------------------------------------------------------ desktop app window
  // Inside the SlidePull app (pywebview) links with "download" can't save by themselves:
  // hand them to the app, which shows a native Save dialog.
  if (/[?&]app=1\b/.test(location.search)) sessionStorage.setItem("slidepull.app", "1");
  const inApp = () => !!(window.pywebview && window.pywebview.api) ||
    (sessionStorage.getItem("slidepull.app") === "1" && !!window.pywebview);
  const FILE_RE = /\/api\/jobs\/([^/]+)\/files\/([^?#]+)/;
  document.addEventListener("click", async (e) => {
    const a = e.target.closest("a[download]");
    if (!a || !inApp() || !a.href) return;
    const u = new URL(a.href, location.href);
    const m = u.pathname.match(FILE_RE);
    if (!m) return;
    e.preventDefault();
    const name = u.searchParams.get("download") || decodeURIComponent(m[2].split("/").pop());
    try {
      const res = await window.pywebview.api.save_file(decodeURIComponent(m[1]), decodeURIComponent(m[2]), name);
      if (res && res.ok) toast(`Saved: ${res.path}`);
      else if (res && !res.cancelled) toast(res.error || "That file couldn't be saved.", { error: true });
    } catch (err) { toast("That file couldn't be saved.", { error: true }); }
  }, true);
  function setupAppMenu() {
    if (!inApp()) return;
    const mac = /Mac/i.test(navigator.platform || navigator.userAgent);
    const btn = $("rv-show-files");
    btn.textContent = mac ? "Show in Finder" : "Show in Explorer";
    btn.hidden = false;
  }
  $("rv-show-files").addEventListener("click", () => {
    if (inApp() && rv.id) window.pywebview.api.open_folder(rv.id);
  });
  window.addEventListener("pywebviewready", setupAppMenu);
  setupAppMenu();

  // ------------------------------------------------------------------ start
  route();
})();
