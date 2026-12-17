"""In-process job store + thread-pool runner.

Each job lives in ``<data_dir>/<id>/`` with ``job.json`` (state, so a restart
can list old jobs), ``video.mp4``, ``slides/`` and ``slides.zip``. HTTP
headers (cookies) are kept in memory only and never written to disk.
"""

from __future__ import annotations

import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
import traceback
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from ..core import pipeline
from ..core.errors import SlidePullError
from ..core.slides import SlideOptions

log = logging.getLogger("slidepull.jobs")

JOB_ID_RE = re.compile(r"^[a-f0-9]{8,32}$")
ACTIVE = ("queued", "running")
MAX_LISTED = 50

INTERNAL_ERROR_MESSAGE = (
    "Something went wrong on our side while processing this recording. "
    "Please try again; if it keeps happening, contact support."
)


class _Cancelled(Exception):
    pass


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


_GENERIC_NAMES = {"master", "index", "playlist", "chunklist", "manifest", "prog_index", "media",
                  "video", "stream", "hls", "output", "out", "main", "default", "mono", "stereo"}


def _looks_random(words: str, strict: bool = True) -> bool:
    """A token rather than a name: long hex/base64-ish runs, mostly digits, ids."""
    low = words.lower()
    if re.fullmatch(r"(\d+p?|v\d+|\d+x\d+|chunklist.*|seg(ment)?\s*\d+)", low):
        return True
    for tok in words.split():
        if len(tok) >= 12 and re.search(r"\d", tok) and re.search(r"[A-Za-z]", tok):
            return True          # e.g. 'a8F3kQ9zL2xM', a uuid chunk
        if re.fullmatch(r"[a-f0-9]{8,}", tok.lower()):
            return True          # hex hashes / ids
    if not strict:
        return not any(c.isalpha() for c in words)
    letters = sum(c.isalpha() for c in words)
    digits = sum(c.isdigit() for c in words)
    return letters < 3 or digits > letters


def fallback_title(ts: float | None = None) -> str:
    """'Recording · 14 Dec, 17:48' in this computer's local time."""
    t = time.localtime(ts if ts is not None else time.time())
    return f"Recording · {t.tm_mday} {time.strftime('%b', t)}, {time.strftime('%H:%M', t)}"


def make_title(label: str, ts: float | None = None) -> str:
    """A friendly job name, never a hash or an id.

    Upload: the file name without its extension. Link: the last part of the path
    that looks human ('.../q4-partner/master.m3u8' -> 'Q4 partner'). Otherwise
    'Recording · 14 Dec, 17:48'."""
    if label and "://" not in label:
        stem = os.path.splitext(Path(str(label).replace("\\", "/")).name)[0]
        words = re.sub(r"[_]+", " ", stem).strip(" .-")
        if words and not _looks_random(words, strict=False):
            return words[:80]
        return fallback_title(ts)
    parts = [urllib.parse.unquote(p) for p in urllib.parse.urlparse(label or "").path.split("/") if p]
    for part in reversed(parts):
        stem = os.path.splitext(part)[0] if "." in part[-6:] else part
        words = re.sub(r"[_\-.+]+", " ", stem).strip()
        if not words:
            continue
        if words.lower() in _GENERIC_NAMES or _looks_random(words):
            continue
        return (words[:1].upper() + words[1:])[:80]
    return fallback_title(ts)


class Job:
    PUBLIC = ("id", "status", "stage", "progress", "message", "error", "error_type",
              "result", "created_at")

    def __init__(self, job_id: str, job_dir: Path, **kw):
        self.id = job_id
        self.dir = job_dir
        self.status = kw.get("status", "queued")
        self.stage = kw.get("stage", "probe")
        self.progress = float(kw.get("progress", 0.0))
        self.stage_progress = float(kw.get("stage_progress", 0.0))
        self.message = kw.get("message", "Waiting to start…")
        self.error = kw.get("error")
        self.error_type = kw.get("error_type")
        self.result = kw.get("result")
        self.created_at = kw.get("created_at") or _now_iso()
        self.updated_at = kw.get("updated_at") or self.created_at
        self.created_ts = float(kw.get("created_ts") or time.time())
        self.kind = kw.get("kind", "url")          # "url" | "upload"
        self.source = kw.get("source", "")          # URL or path to the uploaded file
        self.source_label = kw.get("source_label", "")
        self.title = kw.get("title") or make_title(self.source_label)
        self.options = kw.get("options") or SlideOptions().to_dict()
        self.skip_slides = bool(kw.get("skip_slides", False))
        self.revision = int(kw.get("revision", 0))
        self.media_duration = kw.get("media_duration")   # recording length, once probed
        self.export_formats = list(kw.get("export_formats") or ["pdf"])  # "pdf" and/or "pptx"
        self.started_ts: float | None = None             # when the current run started
        self.stage_ts: float | None = None               # when the current stage started
        self.headers: dict[str, str] = {}           # memory only
        self.version = 0
        self.cancelled = False
        self.lock = threading.RLock()
        self._last_save = 0.0

    # -- serialisation -------------------------------------------------------
    def public(self, summary: bool = False) -> dict:
        with self.lock:
            d = {k: getattr(self, k) for k in self.PUBLIC}
            d["progress"] = round(float(self.progress), 4)
            d.update({
                "stage_progress": round(float(self.stage_progress), 4),
                "updated_at": self.updated_at,
                "title": self.title,
                "source": self.source_label,
                "kind": self.kind,
                "skip_slides": self.skip_slides,
                "options": self.options,
                "revision": self.revision,
                "media_duration": self.media_duration,
                "export_formats": list(self.export_formats),
            })
            now = time.time()
            running = self.status in ACTIVE and self.started_ts is not None
            d["elapsed"] = round(now - self.started_ts, 1) if running else None
            d["stage_elapsed"] = round(now - self.stage_ts, 1) if running and self.stage_ts else None
            if d["result"] is not None:
                d["result"] = dict(d["result"])
                if summary:
                    first = (d["result"].get("slides") or [{}])[0]
                    d["result"]["thumb_url"] = first.get("image_url")
                    d["result"].pop("slides", None)
                    d["result"].pop("motion_boxes", None)
                    d["result"].pop("full_frame_spans", None)
            return json.loads(json.dumps(d))  # deep copy, JSON-safe

    def to_record(self) -> dict:
        d = self.public()
        d.update({"source_path": self.source, "created_ts": self.created_ts})
        return d

    def save(self, force: bool = True) -> None:
        now = time.monotonic()
        if not force and now - self._last_save < 2.0:
            return
        self._last_save = now
        if not self.dir.exists():
            return
        tmp = self.dir / ".job.json.part"
        try:
            tmp.write_text(json.dumps(self.to_record(), indent=2), encoding="utf-8")
            os.replace(tmp, self.dir / "job.json")
        except OSError:
            log.exception("could not save job %s", self.id)

    def update(self, save: bool = True, **fields) -> None:
        with self.lock:
            stage_changed = "stage" in fields and fields["stage"] != self.stage
            status_changed = "status" in fields and fields["status"] != self.status
            for k, v in fields.items():
                setattr(self, k, v)
            if status_changed and self.status == "running":
                self.started_ts = self.stage_ts = time.time()
            elif stage_changed:
                self.stage_ts = time.time()
            self.updated_at = _now_iso()
            self.version += 1
            if save:
                self.save(force=stage_changed or status_changed or "result" in fields)


class JobStore:
    def __init__(self, data_dir: str | os.PathLike, workers: int = 2):
        self.data_dir = Path(data_dir).expanduser().resolve()
        self.workers = max(1, int(workers))
        self.executor = ThreadPoolExecutor(max_workers=self.workers, thread_name_prefix="slidepull-job")
        self.jobs: dict[str, Job] = {}
        self.lock = threading.RLock()
        self._load()

    # -- persistence ---------------------------------------------------------
    def _load(self) -> None:
        if not self.data_dir.is_dir():
            return
        for jf in self.data_dir.glob("*/job.json"):
            try:
                rec = json.loads(jf.read_text(encoding="utf-8"))
                job_id = rec.get("id") or jf.parent.name
                if not JOB_ID_RE.match(job_id) or job_id != jf.parent.name:
                    continue
                job = Job(job_id, jf.parent, source=rec.get("source_path", ""),
                          source_label=rec.get("source", ""),
                          **{k: v for k, v in rec.items() if k not in ("id", "source", "source_path")})
            except (OSError, ValueError, TypeError):
                log.warning("skipping unreadable job file %s", jf)
                continue
            if job.status in ACTIVE:
                if job.result:
                    job.status, job.message = "done", "Re-detection was interrupted by a restart."
                else:
                    job.status = "failed"
                    job.error = ("The server restarted while this job was running. "
                                 "Please start it again.")
                    job.error_type = "Interrupted"
                job.save()
            self.jobs[job.id] = job

    # -- basic access --------------------------------------------------------
    def new_job_dir(self) -> tuple[str, Path]:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        while True:
            job_id = secrets.token_hex(8)
            d = self.data_dir / job_id
            try:
                d.mkdir()
                return job_id, d
            except FileExistsError:
                continue

    def get(self, job_id: str) -> Job | None:
        if not isinstance(job_id, str) or not JOB_ID_RE.match(job_id):
            return None
        with self.lock:
            return self.jobs.get(job_id)

    def list(self, limit: int = MAX_LISTED) -> list[Job]:
        with self.lock:
            jobs = sorted(self.jobs.values(), key=lambda j: j.created_ts, reverse=True)
        return jobs[:limit]

    def add(self, job: Job) -> Job:
        with self.lock:
            # keep creation order strictly increasing even within the same clock tick
            latest = max((j.created_ts for j in self.jobs.values()), default=0.0)
            if job.created_ts <= latest:
                job.created_ts = latest + 1e-6
            self.jobs[job.id] = job
        job.save()
        return job

    def delete(self, job_id: str) -> bool:
        with self.lock:
            job = self.jobs.pop(job_id, None)
        if job is None:
            return False
        job.cancelled = True
        shutil.rmtree(job.dir, ignore_errors=True)
        return True

    def shutdown(self) -> None:
        for job in list(self.jobs.values()):
            if job.status in ACTIVE:
                job.cancelled = True
        self.executor.shutdown(wait=False, cancel_futures=True)

    # -- running -------------------------------------------------------------
    def _event_cb(self, job: Job):
        def cb(ev: dict) -> None:
            if job.cancelled:
                raise _Cancelled()
            if ev.get("media_duration"):
                job.media_duration = ev["media_duration"]
            job.update(save=False, stage=ev.get("stage", job.stage),
                       progress=float(ev.get("progress", job.progress)),
                       stage_progress=float(ev.get("stage_progress", 0.0)),
                       message=ev.get("message", job.message))
            job.save(force=False)
        return cb

    def _finish(self, job: Job, fn, start_message: str) -> None:
        if job.cancelled:
            return
        job.update(status="running", error=None, error_type=None, progress=0.0, stage_progress=0.0,
                   message=start_message)
        try:
            res = fn()
            if job.cancelled:
                raise _Cancelled()
            result = build_result(job, res)
            n = len(result.get("slides") or [])
            msg = ("Done: video converted." if job.skip_slides and not result.get("slides")
                   else f"Done: {n} slide{'s' if n != 1 else ''} found.")
            job.update(status="done", progress=1.0, stage_progress=1.0, message=msg, result=result,
                       revision=job.revision + 1)
            self._cleanup_upload(job)
        except _Cancelled:
            pass
        except SlidePullError as e:
            if not job.cancelled:
                log.info("job %s failed: %s (%s)", job.id, type(e).__name__, e.detail)
                job.update(status="failed", error=e.message, error_type=type(e).__name__,
                           message=e.message)
        except Exception:  # never leak tracebacks to the user
            log.error("job %s crashed:\n%s", job.id, traceback.format_exc())
            if not job.cancelled:
                job.update(status="failed", error=INTERNAL_ERROR_MESSAGE, error_type="InternalError",
                           message=INTERNAL_ERROR_MESSAGE)
        finally:
            if job.cancelled:
                shutil.rmtree(job.dir, ignore_errors=True)

    def _cleanup_upload(self, job: Job) -> None:
        """An uploaded video has been copied into video.mp4: drop the duplicate."""
        if job.kind == "upload" and job.source:
            p = Path(job.source)
            if p.suffix.lower() not in (".m3u8", ".m3u") and p.exists() and (job.dir / "video.mp4").exists():
                try:
                    if p.resolve() != (job.dir / "video.mp4").resolve():
                        p.unlink()
                except OSError:
                    pass

    def submit(self, job: Job) -> None:
        opts = SlideOptions.from_dict(job.options)

        def work():
            return pipeline.run(job.source, job.dir, dict(job.headers), opts, self._event_cb(job),
                                skip_slides=job.skip_slides, source_label=job.source_label,
                                export_formats=job.export_formats, title=job.title)

        self.executor.submit(self._finish, job, work, "Starting…")

    def submit_redetect(self, job: Job, options: dict, export_formats: list[str] | None = None) -> None:
        merged = dict(job.options)
        merged.update(options or {})
        opts = SlideOptions.from_dict(merged)  # raises InvalidInputError -> 400
        with job.lock:
            if job.status in ACTIVE:
                raise RuntimeError("busy")
            job.options = opts.to_dict()
            if export_formats:
                job.export_formats = list(export_formats)
            job.skip_slides = False
            job.update(status="queued", stage="detect", progress=0.0, stage_progress=0.0,
                       error=None, error_type=None,
                       message="Waiting to re-detect slides…")

        def work():
            return pipeline.redetect(job.dir, opts, self._event_cb(job), source_label=job.source_label,
                                     export_formats=job.export_formats, title=job.title)

        self.executor.submit(self._finish, job, work, "Re-detecting slides…")

    def edit_slides(self, job: Job, add: list, remove: list, confirm: list | None = None,
                    confirm_all: bool = False) -> dict:
        with job.lock:
            res = pipeline.edit_slides(job.dir, add=add, remove=remove, confirm=confirm,
                                       confirm_all=confirm_all, title=job.title)
            job.skip_slides = False
            result = build_result(job, res)
            n = len(result["slides"])
            job.update(result=result, revision=job.revision + 1,
                       message=f"Done: {n} slide{'s' if n != 1 else ''}.")
        return job.public()


def build_result(job: Job, res: dict) -> dict:
    base = f"/api/jobs/{job.id}/files"
    slides_dir = job.dir / "slides"
    slides = []
    for s in res.get("slides") or []:
        item = {
            "index": s["index"],
            "start": s["start"],
            "end": s["end"],
            "capture_time": s.get("capture_time"),
            "score": s.get("score", 0.0),
            "needs_check": bool(s.get("needs_check", False)),
            "manual": bool(s.get("manual", False)),
            "full_frame": bool(s.get("full_frame", False)),
            "check_reason": s.get("check_reason") if s.get("needs_check") else None,
            "image_url": f"{base}/slides/{s['file']}" if s.get("file") else None,
        }
        slides.append(item)
    zip_path = job.dir / "slides.zip"
    return {
        "video_url": f"{base}/video.mp4",
        "zip_url": f"{base}/slides.zip" if zip_path.exists() and (slides or not job.skip_slides) else None,
        # PDF and PowerPoint are always offered when there are slides: a format that wasn't
        # made yet is made on first download (see the files route / pipeline.ensure_export).
        "pdf_url": f"{base}/slides/slides.pdf" if slides else None,
        "pptx_url": f"{base}/slides/slides.pptx" if slides else None,
        "export_formats": list(getattr(job, "export_formats", None) or ["pdf"]),
        "manifest_url": f"{base}/slides/slides.json" if (slides_dir / "slides.json").exists() else None,
        "duration": res.get("duration", res.get("video_duration")),
        "width": res.get("width"),
        "height": res.get("height"),
        "has_audio": res.get("has_audio"),
        "size_bytes": res.get("size_bytes"),
        "warnings": res.get("warnings") or [],
        "motion_boxes": res.get("motion_boxes") or [],
        "full_frame_spans": res.get("full_frame_spans") or [],
        "slide_count": len(slides),
        "needs_check_count": sum(1 for s in slides if s["needs_check"]),
        "slides": slides,
    }
