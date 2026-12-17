"""SlidePull as a desktop app: a local server plus a native window.

``slidepull-app`` (or the packaged SlidePull.app / SlidePull.exe) does this:

1. Picks the data folder for this OS (``user_data_dir``), writes a log there.
2. If SlidePull is already running (the port saved in ``instance.json`` answers
   ``/api/health``), it asks that copy to bring its window to the front (or opens
   it in the browser) and exits: one instance only.
3. Starts the web app (FastAPI + uvicorn) in a background thread on a free port
   (8000 preferred). Phone access is on by default (listens on 0.0.0.0, phones
   need the access key, exactly as ``slidepull serve --host 0.0.0.0``);
   ``SLIDEPULL_PHONE=0`` keeps it on this computer only.
4. Opens a native window (pywebview: WKWebView on macOS, WebView2 on Windows).
   Closing the window stops the server and quits. Without pywebview / WebView2
   it opens the default browser instead and keeps running until Ctrl+C.

Downloads inside the native window go through ``DesktopApi.save_file`` (a native
Save dialog), because web views don't save ``<a download>`` links by themselves.

Environment:
  SLIDEPULL_DATA_DIR   data folder (overrides the per-OS default)
  SLIDEPULL_PHONE=0    don't listen on the network (no phone access)
  SLIDEPULL_PORT       preferred port (default 8000)
  SLIDEPULL_NO_WINDOW=1  don't try the native window (browser fallback path)
  SLIDEPULL_NO_BROWSER=1 don't open a browser either (tests / headless)
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

APP_NAME = "SlidePull"
log = logging.getLogger("slidepull.desktop")

SAVE_KINDS = {"pdf": "slides/slides.pdf", "pptx": "slides/slides.pptx", "zip": "slides.zip", "mp4": "video.mp4"}


# --------------------------------------------------------------------------- #
# Places
# --------------------------------------------------------------------------- #
def user_data_dir(platform: str | None = None, env: dict | None = None, home: Path | None = None) -> Path:
    """Per-OS data folder. ``SLIDEPULL_DATA_DIR`` wins.

    macOS ``~/Library/Application Support/SlidePull``, Windows ``%APPDATA%\\SlidePull``,
    Linux ``$XDG_DATA_HOME/SlidePull`` or ``~/.local/share/SlidePull``."""
    env = os.environ if env is None else env
    platform = platform or sys.platform
    home = home or Path.home()
    if env.get("SLIDEPULL_DATA_DIR"):
        return Path(env["SLIDEPULL_DATA_DIR"]).expanduser()
    if platform == "darwin":
        return home / "Library" / "Application Support" / APP_NAME
    if platform.startswith("win"):
        base = env.get("APPDATA") or str(home / "AppData" / "Roaming")
        return Path(base) / APP_NAME
    base = env.get("XDG_DATA_HOME") or str(home / ".local" / "share")
    return Path(base) / APP_NAME


def setup_logging(data_dir: Path) -> Path:
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / "slidepull.log"
    handler = logging.FileHandler(path, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    return path


# --------------------------------------------------------------------------- #
# Ports / single instance
# --------------------------------------------------------------------------- #
def port_free(port: int, host: str = "0.0.0.0") -> bool:
    # On macOS (BSD sockets) SO_REUSEADDR lets 0.0.0.0:port bind even while another program
    # listens on 127.0.0.1:port; our health check would then reach *that* program. So: no
    # SO_REUSEADDR for the probe, and treat anything already answering on loopback as taken.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as c:
        c.settimeout(0.3)
        if c.connect_ex(("127.0.0.1", port)) == 0:
            return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def find_free_port(prefer: int = 8000, host: str = "0.0.0.0", tries: int = 50) -> int:
    for p in range(prefer, prefer + tries):
        if port_free(p, host):
            return p
    with socket.socket() as s:  # let the OS pick
        s.bind((host, 0))
        return s.getsockname()[1]


def health(port: int, timeout: float = 1.5) -> dict | None:
    """The running SlidePull's /api/health on this computer, or None."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/health", timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) and "ffmpeg" in data else None


def instance_file(data_dir: Path) -> Path:
    return data_dir / "instance.json"


def running_instance(data_dir: Path) -> int | None:
    """Port of a SlidePull already running for this data folder, else None."""
    try:
        port = int(json.loads(instance_file(data_dir).read_text())["port"])
    except Exception:
        return None
    return port if health(port) else None


def write_instance(data_dir: Path, port: int) -> None:
    instance_file(data_dir).write_text(json.dumps({"port": port, "pid": os.getpid()}))


def clear_instance(data_dir: Path) -> None:
    try:
        rec = json.loads(instance_file(data_dir).read_text())
        if rec.get("pid") == os.getpid():
            instance_file(data_dir).unlink()
    except Exception:
        pass


def wait_healthy(port: int, timeout: float = 30.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if health(port, timeout=1.0):
            return True
        time.sleep(0.15)
    return False


def ask_to_focus(port: int) -> bool:
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/app/focus", data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# Windows: no console window flashing up for every ffmpeg call
# --------------------------------------------------------------------------- #
def hide_child_consoles() -> None:
    if os.name != "nt" or getattr(subprocess.Popen, "_slidepull_patched", False):
        return
    flag = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    original = subprocess.Popen.__init__

    def __init__(self, *args, **kwargs):  # noqa: N807
        kwargs["creationflags"] = kwargs.get("creationflags", 0) | flag
        original(self, *args, **kwargs)

    subprocess.Popen.__init__ = __init__  # type: ignore[method-assign]
    subprocess.Popen._slidepull_patched = True  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# Native-window bridge (window.pywebview.api.*)
# --------------------------------------------------------------------------- #
def open_in_file_manager(path: Path) -> None:
    if sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    elif os.name == "nt":
        os.startfile(str(path))  # type: ignore[attr-defined]
    else:
        subprocess.Popen(["xdg-open", str(path)])


class DesktopApi:
    """Methods the page can call inside the native window (pywebview js_api)."""

    def __init__(self, store, window_ref: list):
        self._store = store
        self._window = window_ref  # [window] once created

    def _job_file(self, job_id: str, rel: str) -> Path | None:
        job = self._store.get(job_id)
        if job is None or not isinstance(rel, str):
            return None
        root = job.dir.resolve()
        rel = rel.split("?")[0]
        if not rel or rel.startswith(("/", "\\")) or ".." in Path(rel).parts or "\\" in rel:
            return None
        target = (root / rel).resolve()
        return target if target.is_relative_to(root) and target.is_file() and target.name != "job.json" else None

    def save_file(self, job_id: str, rel: str, filename: str = "") -> dict:
        """Ask where to save a job's file (PDF / ZIP / MP4 / PNG) and copy it there."""
        rel = SAVE_KINDS.get(rel, rel)
        src = self._job_file(job_id, rel)
        if src is None and rel in ("slides/slides.pdf", "slides/slides.pptx"):
            job = self._store.get(job_id)
            if job is not None and job.status == "done":  # not made yet: make it now
                from .core.pipeline import ensure_export
                ensure_export(job.dir, rel.rsplit(".", 1)[1], job.title)
                src = self._job_file(job_id, rel)
        if src is None:
            return {"ok": False, "error": "That file isn't there any more."}
        name = re.sub(r'[\\/:*?"<>|]+', "_", filename or src.name).strip() or src.name
        import webview  # only ever called inside the native window
        win = self._window[0]
        fd = getattr(webview, "FileDialog", None)
        save_kind = fd.SAVE if fd is not None else webview.SAVE_DIALOG  # pywebview 5 vs 6
        chosen = win.create_file_dialog(save_kind, directory=str(Path.home() / "Downloads"),
                                        save_filename=name)
        if not chosen:
            return {"ok": False, "cancelled": True}
        dest = Path(chosen if isinstance(chosen, str) else chosen[0])
        shutil.copyfile(src, dest)
        log.info("saved %s -> %s", src, dest)
        return {"ok": True, "path": str(dest)}

    def open_folder(self, job_id: str) -> dict:
        job = self._store.get(job_id)
        if job is None:
            return {"ok": False}
        target = job.dir / "slides" if (job.dir / "slides").is_dir() else job.dir
        open_in_file_manager(target)
        return {"ok": True}


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #
def main(argv: list[str] | None = None) -> int:
    # A windowed (no console) app has no stdout/stderr on Windows: give prints somewhere to go.
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    hide_child_consoles()
    data_dir = user_data_dir()
    log_path = setup_logging(data_dir)
    os.environ.setdefault("SLIDEPULL_DATA_DIR", str(data_dir))

    existing = running_instance(data_dir)
    if existing:
        log.info("already running on port %s", existing)
        if not ask_to_focus(existing) and os.environ.get("SLIDEPULL_NO_BROWSER") != "1":
            webbrowser.open(f"http://127.0.0.1:{existing}/")
        print(f"SlidePull is already running: http://127.0.0.1:{existing}/")
        return 0

    import uvicorn

    from .api.app import create_app

    phone = os.environ.get("SLIDEPULL_PHONE", "1") != "0"
    host = "0.0.0.0" if phone else "127.0.0.1"
    port = find_free_port(int(os.environ.get("SLIDEPULL_PORT", "8000") or 8000), host)
    app = create_app(data_dir=data_dir, listen_host=host)
    window_ref: list = []
    focus_handlers: list = []
    app.state.on_focus = lambda: [f() for f in focus_handlers]

    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning",
                                           log_config=None))
    thread = threading.Thread(target=server.run, name="slidepull-server", daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{port}/"
    if not wait_healthy(port):
        log.error("server did not start on port %s", port)
        print("SlidePull couldn't start its local server. Details: " + str(log_path), file=sys.stderr)
        return 1
    write_instance(data_dir, port)
    log.info("running at %s (phone access %s), data in %s", url, "on" if phone else "off", data_dir)
    print(f"SlidePull is running at {url}", flush=True)

    def stop() -> None:
        server.should_exit = True
        thread.join(timeout=10)
        clear_instance(data_dir)
        app.state.store.shutdown()

    def _terminate(*_a):
        raise KeyboardInterrupt  # SIGTERM (logout, kill): stop cleanly like Ctrl+C

    try:
        import signal
        signal.signal(signal.SIGTERM, _terminate)
    except (ValueError, OSError):  # not in the main thread
        pass

    try:
        if os.environ.get("SLIDEPULL_NO_WINDOW") != "1" and _run_window(url, app, window_ref, focus_handlers):
            return 0
        # Fallback: the default browser; keep serving until Ctrl+C.
        if os.environ.get("SLIDEPULL_NO_BROWSER") != "1":
            webbrowser.open(url)
        focus_handlers.append(lambda: os.environ.get("SLIDEPULL_NO_BROWSER") == "1" or webbrowser.open(url))
        print("Keep this window open while you use SlidePull. Press Ctrl+C to quit.", flush=True)
        while thread.is_alive():
            thread.join(timeout=0.5)
        return 0
    except KeyboardInterrupt:
        return 0
    finally:
        stop()


def _run_window(url: str, app, window_ref: list, focus_handlers: list) -> bool:
    """Show the native window; returns False if no native web view is available."""
    try:
        import webview
    except Exception as e:  # not installed
        log.info("pywebview unavailable (%s): using the browser", e)
        return False
    api = DesktopApi(app.state.store, window_ref)
    try:
        win = webview.create_window(APP_NAME, url + "?app=1", width=1280, height=860, min_size=(900, 640),
                                    js_api=api, text_select=True)
    except Exception as e:
        log.warning("could not create the window: %s", e)
        return False
    window_ref.append(win)

    def focus() -> None:
        try:
            win.restore()
            win.show()
            win.on_top = True
            win.on_top = False
        except Exception:
            pass

    focus_handlers.append(focus)
    try:
        webview.start(private_mode=False)  # blocks until the window is closed
    except Exception as e:  # e.g. no WebView2 runtime on Windows
        log.warning("native window failed (%s): using the browser", e)
        return False
    return True


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
