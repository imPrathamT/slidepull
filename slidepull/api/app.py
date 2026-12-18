"""FastAPI app: the local SlidePull web service + UI.

``create_app(data_dir=None, workers=None)`` builds an isolated app (tests use
this); the module-level ``app`` reads SLIDEPULL_DATA_DIR / SLIDEPULL_WORKERS.
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import shutil
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from python_multipart import MultipartParser
from python_multipart.multipart import parse_options_header
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import __version__
from ..core.errors import InvalidInputError, SlidePullError
from ..core.probe import (
    absolutize_playlist,
    clean_headers,
    ffmpeg_version,
    is_url,
    relative_uris,
)
from ..core import pipeline
from ..core.detect_source import check_dash_drm, classify_head, probe_media
from ..core.export import normalize_formats
from ..core.slides import SlideOptions
from . import access
from .jobs import ACTIVE, Job, JobStore, make_title

log = logging.getLogger("slidepull.api")

STATIC_DIR = Path(__file__).resolve().parent.parent / "web" / "static"
MAX_UPLOAD_BYTES = 5 * 1024 ** 3  # 5 GB (override with SLIDEPULL_MAX_UPLOAD_BYTES)
FORM_FIELD_LIMIT = 1024 * 1024


class BadRequest(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def _err(message: str, status: int = 400) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


# --------------------------------------------------------------------------- #
# Input parsing helpers
# --------------------------------------------------------------------------- #
def parse_headers_input(value) -> dict[str, str]:
    """Accept a dict, a list of 'Name: value' strings, or newline separated text."""
    if value in (None, "", {}, []):
        return {}
    pairs: dict[str, str] = {}
    if isinstance(value, dict):
        pairs = {str(k): "" if v is None else str(v) for k, v in value.items()}
    else:
        lines = value.splitlines() if isinstance(value, str) else value
        if not isinstance(lines, list):
            raise BadRequest("'headers' must be an object like {\"Cookie\": \"...\"}.")
        for line in lines:
            if not isinstance(line, str):
                raise BadRequest("'headers' must be an object like {\"Cookie\": \"...\"}.")
            line = line.strip()
            if not line:
                continue
            name, sep, val = line.partition(":")
            if not sep or not name.strip():
                if "=" in line and not sep:  # a bare cookie string: "a=b; c=d"
                    pairs["Cookie"] = line
                    continue
                raise BadRequest(f"'{line[:60]}' isn't a header. Use one 'Name: value' per line.")
            pairs[name.strip()] = val.strip()
    try:
        return clean_headers(pairs)
    except InvalidInputError as e:
        raise BadRequest(e.message) from None


def parse_options_input(value) -> dict:
    if value in (None, "", {}):
        return SlideOptions().to_dict()
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise BadRequest("'options' must be valid JSON, e.g. {\"sensitivity\": 0.6}.") from None
    if not isinstance(value, dict):
        raise BadRequest("'options' must be an object, e.g. {\"sensitivity\": 0.6}.")
    try:
        return SlideOptions.from_dict(value).to_dict()
    except InvalidInputError as e:
        raise BadRequest(e.message) from None
    except TypeError:
        raise BadRequest("'options' contains a value of the wrong type.") from None


def parse_formats_input(value) -> list[str]:
    """export_formats: "pdf" | "pptx" | "both" | ["pdf", "pptx"]; default ["pdf"]."""
    try:
        return normalize_formats(value)
    except InvalidInputError as e:
        raise BadRequest(e.message) from None


def parse_bool(value, name: str) -> bool:
    if isinstance(value, bool):
        return value
    if value in (None, ""):
        return False
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str) and value.strip().lower() in ("1", "true", "yes", "on", "0", "false", "no", "off"):
        return value.strip().lower() in ("1", "true", "yes", "on")
    raise BadRequest(f"'{name}' must be true or false.")


_URL_RE = re.compile(r"(blob:)?(https?://[^\s<>\"'`]+)", re.IGNORECASE)
_TRAILING = ".,;:!?'\"»”’)]}>*_~"
_PAIRS = {")": "(", "]": "[", "}": "{"}


def _trim_url(u: str) -> str:
    """Drop punctuation glued to the end of a link in a sentence ("…/index.m3u8)."),
    keeping a closing bracket that belongs to the link itself."""
    while u and u[-1] in _TRAILING:
        ch = u[-1]
        if ch in _PAIRS and u.count(_PAIRS[ch]) >= u.count(ch):
            break
        u = u[:-1]
    return u


def extract_link(text) -> str | None:
    """The link inside pasted text: a whole chat message, '<https://…>', a link
    with words or punctuation around it. The first http(s) link wins, but one
    containing '.m3u8' is preferred. Returns 'blob:…' only if that is all
    there is (so the caller can explain it), None if there is no link."""
    if not isinstance(text, str):
        return None
    found, blobs = [], []
    for m in _URL_RE.finditer(text):
        u = _trim_url(m.group(2))
        if len(u) <= len("https://"):
            continue
        (blobs if m.group(1) else found).append(u)
    if found:
        for u in found:
            if ".m3u8" in u.lower():
                return u
        return found[0]
    if blobs:
        return "blob:" + blobs[0]
    return None


def validate_url(url) -> str:
    if not isinstance(url, str) or not url.strip():
        raise BadRequest("Paste the link to your recording, or choose a video file.")
    url = url.strip()
    url = extract_link(url) or url
    if url.lower().startswith("blob:"):
        raise BadRequest(
            "That link only works inside your browser tab. Download the recording and drop the file "
            "here, or copy the video's real link (see “Where do I find the link?” on the home page)."
        )
    if len(url) > 8192:
        raise BadRequest("That link is too long.")
    if not is_url(url):
        raise BadRequest("That doesn't look like a link. Paste the whole link (it starts with https://), "
                         "or choose a video file.")
    return url


def safe_filename(name: str, default: str = "upload.mp4") -> str:
    name = Path(str(name or "").replace("\\", "/")).name
    stem, ext = os.path.splitext(name)
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "_", stem).strip(" ._")[:80]
    ext = re.sub(r"[^A-Za-z0-9.]+", "", ext)[:10].lower()
    if not stem:
        return default
    return stem + ext


class UploadTooLarge(Exception):
    pass


async def stream_multipart(request: Request, dest_dir: Path, max_bytes: int) -> tuple[dict, dict | None]:
    """Parse a multipart body, streaming the ``file`` part straight to disk."""
    ctype, params = parse_options_header(request.headers.get("content-type", ""))
    boundary = params.get(b"boundary")
    if not boundary:
        raise BadRequest("The upload is malformed (no multipart boundary).")

    fields: dict[str, str] = {}
    state = {"headers": {}, "hfield": b"", "hvalue": b"", "name": None, "filename": None,
             "buf": bytearray(), "fh": None, "size": 0, "path": None}
    file_info: dict | None = None
    errors: list[Exception] = []

    def on_part_begin():
        state.update(headers={}, hfield=b"", hvalue=b"", name=None, filename=None, buf=bytearray())

    def on_header_field(data, start, end):
        state["hfield"] += data[start:end]

    def on_header_value(data, start, end):
        state["hvalue"] += data[start:end]

    def on_header_end():
        state["headers"][state["hfield"].lower()] = state["hvalue"]
        state["hfield"], state["hvalue"] = b"", b""

    def on_headers_finished():
        nonlocal file_info
        disp, opts = parse_options_header(state["headers"].get(b"content-disposition", b""))
        name = opts.get(b"name", b"").decode("utf-8", "replace")
        filename = opts.get(b"filename")
        state["name"] = name
        state["filename"] = filename.decode("utf-8", "replace") if filename is not None else None
        if name == "file" and state["filename"] is not None and file_info is None:
            # Any file name is fine: what it is gets decided by its content after the upload.
            fname = safe_filename(state["filename"], "upload")
            up = dest_dir / "upload"
            up.mkdir(parents=True, exist_ok=True)
            state["path"] = up / fname
            state["fh"] = open(state["path"], "wb")
            state["size"] = 0
            file_info = {"path": state["path"], "filename": state["filename"], "size": 0}

    def on_part_data(data, start, end):
        if errors:
            return
        chunk = data[start:end]
        if state["fh"] is not None:
            state["size"] += len(chunk)
            if state["size"] > max_bytes:
                errors.append(UploadTooLarge())
                return
            state["fh"].write(chunk)
        elif state["filename"] is None:
            state["buf"] += chunk
            if len(state["buf"]) > FORM_FIELD_LIMIT:
                errors.append(BadRequest(f"The form field '{state['name']}' is too large."))

    def on_part_end():
        if state["fh"] is not None:
            state["fh"].close()
            if file_info is not None:
                file_info["size"] = state["size"]
            state["fh"] = None
        elif state["filename"] is None and state["name"]:
            fields[state["name"]] = bytes(state["buf"]).decode("utf-8", "replace")

    parser = MultipartParser(boundary, {
        "on_part_begin": on_part_begin, "on_header_field": on_header_field,
        "on_header_value": on_header_value, "on_header_end": on_header_end,
        "on_headers_finished": on_headers_finished, "on_part_data": on_part_data,
        "on_part_end": on_part_end,
    })
    try:
        async for chunk in request.stream():
            if chunk:
                parser.write(chunk)
            if errors:
                break
        if not errors:
            parser.finalize()
    except (BadRequest, UploadTooLarge):
        raise
    except Exception:
        raise BadRequest("The upload is malformed or was interrupted. Please try again.") from None
    finally:
        if state["fh"] is not None:
            state["fh"].close()
    if errors:
        raise errors[0]
    return fields, file_info


# --------------------------------------------------------------------------- #
# App factory
# --------------------------------------------------------------------------- #
def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, "") or default))
    except ValueError:
        return default


def create_app(data_dir: str | os.PathLike | None = None, workers: int | None = None,
               listen_host: str | None = None) -> FastAPI:
    """``listen_host``: the address the server is bound to (``slidepull serve --host``);
    phones can only reach it when that isn't loopback. Defaults to $SLIDEPULL_HOST."""
    data_dir = Path(data_dir or os.environ.get("SLIDEPULL_DATA_DIR") or "./slidepull-data")
    workers = int(workers) if workers else _int_env("SLIDEPULL_WORKERS", 2)
    max_upload = _int_env("SLIDEPULL_MAX_UPLOAD_BYTES", MAX_UPLOAD_BYTES)
    store = JobStore(data_dir, workers)

    @asynccontextmanager
    async def lifespan(_app):
        yield
        store.shutdown()

    app = FastAPI(title="SlidePull", version=__version__, lifespan=lifespan,
                  docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json")
    app.state.store = store
    app.state.max_upload = max_upload
    app.state.data_dir = store.data_dir
    app.state.listen_host = listen_host or os.environ.get("SLIDEPULL_HOST") or None
    app.state.access_key = access.AccessKey(store.data_dir)
    app.add_middleware(access.AccessGuard, key=app.state.access_key)

    # ---- error handlers: always {"error": "..."} and never a traceback ----
    @app.exception_handler(StarletteHTTPException)
    async def http_exc(_req, exc: StarletteHTTPException):
        msg = exc.detail if isinstance(exc.detail, str) else "Request failed."
        if exc.status_code == 404:
            msg = "Not found."
        elif exc.status_code == 405:
            msg = "That action isn't allowed here."
        return JSONResponse({"error": msg}, status_code=exc.status_code)

    @app.exception_handler(RequestValidationError)
    async def validation_exc(_req, exc: RequestValidationError):
        return _err("The request is missing information or has the wrong format.")

    @app.exception_handler(BadRequest)
    async def bad_request(_req, exc: BadRequest):
        return _err(exc.message, exc.status)

    @app.exception_handler(Exception)
    async def unhandled(_req, exc: Exception):
        log.exception("unhandled error")
        return _err("Something went wrong on our side. Please try again.", 500)

    def get_job(job_id: str) -> Job:
        job = store.get(job_id)
        if job is None:
            raise BadRequest("That job doesn't exist (it may have been deleted).", 404)
        return job

    # ---- UI -------------------------------------------------------------------
    index_html = STATIC_DIR / "index.html"

    def ui() -> Response:
        if index_html.exists():
            return FileResponse(index_html, media_type="text/html", headers={"Cache-Control": "no-cache"})
        return Response("<h1>SlidePull</h1><p>UI files are missing.</p>", media_type="text/html")

    @app.get("/", include_in_schema=False)
    async def home():
        return ui()

    @app.get("/jobs/{job_id}", include_in_schema=False)
    async def job_page(job_id: str):
        return ui()

    if STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.get("/favicon.ico", include_in_schema=False)
    async def favicon():
        return FileResponse(STATIC_DIR / "icons" / "icon-32.png", media_type="image/png")

    @app.get("/manifest.webmanifest", include_in_schema=False)
    async def manifest(request: Request):
        # A phone's home-screen app keeps its own cookies (iOS), so its start URL
        # carries the key; only clients that already have access ever see it.
        start = "/"
        if not access.is_loopback(request.client.host if request.client else None):
            start = "/?key=" + urllib.parse.quote(app.state.access_key.get())
        data = {
            "name": "SlidePull",
            "short_name": "SlidePull",
            "description": "Turn your webinar recordings into an MP4 and a deck of slides.",
            "id": "/",
            "start_url": start,
            "scope": "/",
            "display": "standalone",
            "theme_color": "#10261B",       # forest (the header band)
            "background_color": "#F4F7F1",  # paper (the page)
            "icons": [
                {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
                {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
                {"src": "/static/icons/icon-1024.png", "sizes": "1024x1024", "type": "image/png"},
                {"src": "/static/icons/icon.svg", "sizes": "any", "type": "image/svg+xml"},
            ],
        }
        return Response(json.dumps(data, indent=2), media_type="application/manifest+json",
                        headers={"Cache-Control": "no-cache"})

    # ---- API ------------------------------------------------------------------
    @app.get("/api/health")
    async def health():
        version = await run_in_threadpool(ffmpeg_version)
        if not version:
            return JSONResponse({"ok": False, "ffmpeg": None,
                                 "error": "ffmpeg isn't installed on the server."}, status_code=503)
        return {"ok": True, "ffmpeg": version, "version": __version__, "cloud": access.cloud_mode(),
                "upload_limit_mb": int(os.environ.get("SLIDEPULL_UPLOAD_LIMIT_MB", "0") or 0)}

    @app.get("/api/phone-link")
    async def phone_link(request: Request):
        """The link (with the access key) for a phone on the same Wi-Fi. This computer only."""
        if not access.is_loopback(request.client.host if request.client else None):
            raise BadRequest("The phone link is only shown on the computer running SlidePull.", 403)
        host = app.state.listen_host
        port = request.url.port or (443 if request.url.scheme == "https" else 80)
        if access.is_local_bind(host):
            return {"enabled": False, "ips": [], "urls": [], "url": None, "qr_svg": None, "port": port,
                    "message": "Phone access is off. Start SlidePull with the 'Start SlidePull' launcher "
                               "to use it on your phone.",
                    "command": "slidepull serve --host 0.0.0.0"}
        ips = await run_in_threadpool(access.lan_ipv4s)
        if host not in ("0.0.0.0", "::", "") and host not in ips:
            ips = [host]
        key = app.state.access_key.get()
        urls = access.phone_urls(port, key, ips)
        return {"enabled": True, "ips": ips, "urls": urls, "url": urls[0] if urls else None,
                "qr_svg": access.qr_svg(urls[0]) if urls else None, "port": port,
                "message": None if urls else
                "This computer isn't on a network yet. Connect it to Wi-Fi (the same one as your phone)."}

    @app.post("/api/app/focus", include_in_schema=False)
    async def app_focus(request: Request):
        """Desktop app: a second launch asks the running one to come to the front."""
        if not access.is_loopback(request.client.host if request.client else None):
            raise BadRequest("Not allowed.", 403)
        cb = getattr(app.state, "on_focus", None)
        if cb is None:
            raise BadRequest("Not found.", 404)
        await run_in_threadpool(cb)
        return {"ok": True}

    @app.post("/api/jobs", status_code=202)
    async def create_job(request: Request):
        ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
        if ctype == "multipart/form-data":
            return await _create_upload_job(request)
        if ctype in ("application/json", "") or ctype.endswith("+json"):
            raw = await request.body()
            if not raw.strip():
                raise BadRequest("Please paste the link to your recording, or upload a file.")
            try:
                body = json.loads(raw)
            except ValueError:
                raise BadRequest("The request body isn't valid JSON.") from None
            if not isinstance(body, dict):
                raise BadRequest("The request body must be a JSON object.")
            return _create_url_job(body)
        raise BadRequest("Send JSON with a 'url', or upload a file as multipart/form-data.", 400)

    def _create_url_job(body: dict) -> JSONResponse:
        url = validate_url(body.get("url"))
        headers = parse_headers_input(body.get("headers"))
        options = parse_options_input(body.get("options"))
        skip = parse_bool(body.get("skip_slides", False), "skip_slides")
        formats = parse_formats_input(body.get("export_formats"))
        job_id, job_dir = store.new_job_dir()
        label = urllib.parse.urlunparse(urllib.parse.urlparse(url)._replace(query="", fragment=""))
        job = Job(job_id, job_dir, kind="url", source=url, source_label=label,
                  title=make_title(label), options=options, skip_slides=skip, export_formats=formats)
        job.headers = headers
        store.add(job)
        store.submit(job)
        return JSONResponse({"id": job_id, "status": "queued"}, status_code=202)

    async def _create_upload_job(request: Request) -> JSONResponse:
        max_upload = int(app.state.max_upload)
        length = request.headers.get("content-length")
        if length and length.isdigit() and int(length) > max_upload + FORM_FIELD_LIMIT * 4:
            raise BadRequest(_too_large_message(max_upload))
        job_id, job_dir = store.new_job_dir()
        try:
            try:
                fields, finfo = await stream_multipart(request, job_dir, max_upload)
            except UploadTooLarge:
                raise BadRequest(_too_large_message(max_upload)) from None
            if finfo is None:
                if fields.get("url"):
                    shutil.rmtree(job_dir, ignore_errors=True)
                    return _create_url_job(dict(fields))
                raise BadRequest("Please choose a video file to upload.")
            if finfo["size"] == 0:
                raise BadRequest("That file is empty. Choose the recording itself.")
            options = parse_options_input(fields.get("options"))
            skip = parse_bool(fields.get("skip_slides", False), "skip_slides")
            raw_formats = fields.get("export_formats")
            if raw_formats and raw_formats.strip().startswith("["):
                try:
                    raw_formats = json.loads(raw_formats)
                except ValueError:
                    raise BadRequest("'export_formats' must be pdf, pptx or both.") from None
            formats = parse_formats_input(raw_formats)
            path: Path = finfo["path"]
            await run_in_threadpool(_check_upload, path, finfo["filename"], (fields.get("base_url") or "").strip())
            job = Job(job_id, job_dir, kind="upload", source=str(path), source_label=finfo["filename"],
                      title=make_title(finfo["filename"]), options=options, skip_slides=skip,
                      export_formats=formats)
            store.add(job)
            store.submit(job)
            return JSONResponse({"id": job_id, "status": "queued"}, status_code=202)
        except BaseException:
            if store.get(job_id) is None:
                shutil.rmtree(job_dir, ignore_errors=True)
            raise

    def _check_upload(path: Path, filename: str, base_url: str) -> None:
        """Decide by content what was uploaded; 400 for anything that isn't a recording."""
        shown = safe_filename(filename, "upload")
        try:
            with open(path, "rb") as fh:
                head = fh.read(65536)
            kind = classify_head(head, "", shown)
            if kind == "hls":
                _prepare_playlist_upload(path, base_url)
            elif kind == "dash":
                _prepare_dash_upload(path, base_url)
            else:
                probe_media(str(path), name=shown)
        except SlidePullError as e:
            raise BadRequest(e.message) from None

    def _prepare_dash_upload(path: Path, base_url: str) -> None:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        check_dash_drm(text)
        if base_url:
            if not is_url(base_url):
                raise BadRequest("The base URL must start with http:// or https://.")
            base = base_url if base_url.endswith("/") else base_url + "/"
            text = re.sub(r"(<(?:\w+:)?MPD\b[^>]*>)", lambda m: m.group(1) + f"<BaseURL>{html.escape(base)}</BaseURL>",
                          text, count=1)
            path.write_text(text, encoding="utf-8")
        elif not re.search(r"<BaseURL>\s*https?://", text) and not re.search(r'(media|initialization)="https?://', text):
            raise BadRequest(
                "This DASH manifest refers to its video pieces by relative paths, so we can't find them "
                "from an upload. Paste the manifest's link instead, or give the base URL "
                "(the link of the folder it came from).")

    def _prepare_playlist_upload(path: Path, base_url: str) -> None:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
        if not text.lstrip().startswith("#EXTM3U"):
            raise BadRequest("That file isn't a stream playlist. Choose the video file itself.")
        if base_url:
            if not is_url(base_url):
                raise BadRequest("The base URL must start with http:// or https://.")
            path.write_text(absolutize_playlist(text, base_url), encoding="utf-8")
        elif relative_uris(text):
            raise BadRequest(
                "This playlist refers to its video pieces by relative paths, so we can't find them "
                "from an upload. Paste the playlist's link instead, or give the base URL "
                "(the link of the folder the playlist came from)."
            )

    @app.get("/api/jobs")
    async def list_jobs():
        return [j.public(summary=True) for j in store.list()]

    @app.get("/api/jobs/{job_id}")
    async def job_status(job_id: str):
        return get_job(job_id).public()

    @app.get("/api/jobs/{job_id}/events")
    async def job_events(job_id: str, request: Request):
        get_job(job_id)

        async def gen():
            last = -1
            idle = 0
            while True:
                job = store.get(job_id)
                if job is None:
                    gone = {"id": job_id, "status": "failed", "stage": None, "progress": 0.0,
                            "message": "This job was deleted.", "error": "This job was deleted.",
                            "error_type": "Deleted", "result": None, "created_at": None}
                    yield f"data: {json.dumps(gone)}\n\n"
                    return
                if job.version != last:
                    last = job.version
                    data = job.public()
                    yield f"data: {json.dumps(data)}\n\n"
                    if data["status"] in ("done", "failed"):
                        return
                    idle = 0
                else:
                    idle += 1
                    if idle % 75 == 0:
                        yield ": keep-alive\n\n"
                if await request.is_disconnected():
                    return
                await asyncio.sleep(0.2)

        return StreamingResponse(gen(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.api_route("/api/jobs/{job_id}/files/{file_path:path}", methods=["GET", "HEAD"])
    async def job_file(job_id: str, file_path: str, download: str | None = None):
        job = get_job(job_id)
        root = job.dir.resolve()
        not_found = BadRequest("File not found.", 404)
        if not file_path or "\x00" in file_path or "\\" in file_path:
            raise not_found
        parts = Path(file_path).parts
        if Path(file_path).is_absolute() or any(p in ("..", ".") or p.startswith(".") for p in parts):
            raise not_found
        if parts and parts[0] == "job.json":
            raise not_found
        try:
            target = (root / file_path).resolve()
        except (OSError, RuntimeError):
            raise not_found from None
        if not target.is_relative_to(root):
            raise not_found
        if not target.is_file() and file_path in ("slides/slides.pdf", "slides/slides.pptx") and job.status == "done":
            # a format that wasn't chosen (or a job from before PowerPoint export): make it now
            made = await run_in_threadpool(pipeline.ensure_export, job.dir, file_path.rsplit(".", 1)[1], job.title)
            if made is not None:
                target = made.resolve()
        if not target.is_file():
            raise not_found
        headers = {"Cache-Control": "no-cache"}
        if download:
            name = safe_filename(download, target.name)
            if not os.path.splitext(name)[1]:
                name += target.suffix
            headers["Content-Disposition"] = (
                f"attachment; filename=\"{name}\"; filename*=UTF-8''{urllib.parse.quote(name)}"
            )
        return FileResponse(target, headers=headers)

    @app.patch("/api/jobs/{job_id}")
    async def rename_job(job_id: str, request: Request):
        """{"title": "..."}: rename a job (shown on Home and Review; saved in job.json)."""
        job = get_job(job_id)
        body = await _json_body(request)
        title = body.get("title")
        if not isinstance(title, str):
            raise BadRequest("Send {\"title\": \"a name for this recording\"}.")
        title = re.sub(r"[\x00-\x1f\x7f]+", " ", title)
        title = re.sub(r"\s+", " ", title).strip()
        if not title:
            raise BadRequest("The name can't be empty.")
        if len(title) > 120:
            raise BadRequest("That name is too long. Keep it under 120 characters.")
        job.update(save=False, title=title)
        pptx = job.dir / "slides" / "slides.pptx"
        if pptx.exists() and job.status == "done":  # the deck's title follows the new name
            pptx.unlink(missing_ok=True)
            await run_in_threadpool(pipeline.ensure_export, job.dir, "pptx", title)
        job.save()
        return job.public()

    @app.delete("/api/jobs/{job_id}")
    async def delete_job(job_id: str):
        get_job(job_id)
        await run_in_threadpool(store.delete, job_id)
        return {"ok": True, "id": job_id}

    @app.post("/api/jobs/{job_id}/redetect", status_code=202)
    async def redetect(job_id: str, request: Request):
        job = get_job(job_id)
        body = await _json_body(request, allow_empty=True)
        options = body.get("options") or {}
        if not isinstance(options, dict):
            raise BadRequest("'options' must be an object, e.g. {\"sensitivity\": 0.6}.")
        if job.status in ACTIVE:
            raise BadRequest("This job is still running. Wait until it has finished.", 409)
        if not (job.dir / "video.mp4").exists():
            raise BadRequest("There's no converted video for this job, so slides can't be re-detected.", 409)
        try:
            formats = parse_formats_input(body["export_formats"]) if "export_formats" in body else None
            store.submit_redetect(job, options, formats)
        except InvalidInputError as e:
            raise BadRequest(e.message) from None
        except TypeError:
            raise BadRequest("'options' contains a value of the wrong type.") from None
        except RuntimeError:
            raise BadRequest("This job is still running. Wait until it has finished.", 409) from None
        return JSONResponse({"id": job_id, "status": "queued"}, status_code=202)

    @app.post("/api/jobs/{job_id}/slides")
    async def edit_slides(job_id: str, request: Request):
        job = get_job(job_id)
        body = await _json_body(request)
        add = body.get("add") if body.get("add") is not None else []
        remove = body.get("remove") if body.get("remove") is not None else []
        confirm = body.get("confirm") if body.get("confirm") is not None else []
        if not isinstance(add, list) or not isinstance(remove, list) or not isinstance(confirm, list):
            raise BadRequest("Send {\"add\": [seconds, ...], \"remove\": [slide numbers, ...], "
                             "\"confirm\": [slide numbers, ...]}.")
        for i in confirm + remove:
            if isinstance(i, bool) or not isinstance(i, int):
                raise BadRequest("Slide numbers must be whole numbers like 3 (counting from 1).")
        confirm_all = body.get("confirm_all", False)
        if not isinstance(confirm_all, bool):
            raise BadRequest("'confirm_all' must be true or false.")
        if job.status != "done":
            raise BadRequest("Slides can only be edited once the job is done.", 409)
        try:
            return await run_in_threadpool(store.edit_slides, job, add, remove, confirm, confirm_all)
        except InvalidInputError as e:
            raise BadRequest(e.message) from None
        except SlidePullError as e:
            raise BadRequest(e.message, 500) from None

    async def _json_body(request: Request, allow_empty: bool = False) -> dict:
        raw = await request.body()
        if not raw.strip():
            if allow_empty:
                return {}
            raise BadRequest("The request body must be JSON.")
        try:
            body = json.loads(raw)
        except ValueError:
            raise BadRequest("The request body isn't valid JSON.") from None
        if not isinstance(body, dict):
            raise BadRequest("The request body must be a JSON object.")
        return body

    return app


def _too_large_message(limit: int) -> str:
    size, unit = float(limit), "bytes"
    for u in ("KB", "MB", "GB"):
        if size < 1024:
            break
        size, unit = size / 1024, u
    size = f"{size:.0f} {unit}" if unit != "bytes" else f"{limit} bytes"
    return (f"That file is too large (the limit is {size}). Paste the stream link instead, "
            "or trim the recording first.")


app = create_app()
