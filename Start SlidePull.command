#!/bin/bash
# Double-click to start SlidePull on this Mac.
# First run sets everything up by itself (about 1-3 minutes); later runs start in seconds.
# Nothing needs admin rights: Python and ffmpeg are kept inside this folder and ~/.local.

cd "$(dirname "$0")" || exit 1
APP_DIR="$(pwd)"
PORT="${SLIDEPULL_PORT:-8000}"
export PATH="$APP_DIR/.venv/bin:$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:$HOME/.homebrew/bin:/usr/local/bin:$PATH"

say_step() { printf '\n\033[1;32m==>\033[0m %s\n' "$1"; }
fail() {
  printf '\n\033[1;31mSetup stopped:\033[0m %s\n' "$1"
  printf 'Details are in %s/.setup.log\n' "$APP_DIR"
  read -r -p "Press Return to close this window." _
  exit 1
}

echo "SlidePull"
echo "---------"

print_phone_link() {
  # Asks the running SlidePull (from this Mac, so it may answer) for the phone link.
  curl -fs "http://127.0.0.1:$1/api/phone-link" 2>/dev/null | "$APP_DIR/.venv/bin/python" -c '
import json, sys
try:
    d = json.load(sys.stdin)
except Exception:
    sys.exit(0)
if d.get("urls"):
    print("On your iPhone (same Wi-Fi), open this in Safari, then Share > Add to Home Screen:")
    for u in d["urls"]:
        print("  " + u)
elif d.get("message"):
    print(d["message"])
' 2>/dev/null
}

# Already running? Just open it.
if curl -fs "http://127.0.0.1:$PORT/api/health" 2>/dev/null | grep -q '"ok"'; then
  say_step "SlidePull is already running. Opening it in your browser."
  print_phone_link "$PORT"
  open "http://127.0.0.1:$PORT"
  exit 0
fi

: > "$APP_DIR/.setup.log"

# 1. uv: installs and manages Python for us, no admin needed.
if ! command -v uv >/dev/null 2>&1; then
  say_step "Installing uv (a small Python manager)…"
  curl -LsSf https://astral.sh/uv/install.sh | env UV_NO_MODIFY_PATH=1 sh >>"$APP_DIR/.setup.log" 2>&1 \
    || fail "couldn't download uv. Check the internet connection and try again."
  export PATH="$HOME/.local/bin:$PATH"
fi

# 2. Python environment with SlidePull in it.
if [ ! -x "$APP_DIR/.venv/bin/slidepull" ] || [ "$APP_DIR/pyproject.toml" -nt "$APP_DIR/.venv/.installed" ]; then
  say_step "Setting up Python and SlidePull (first run or after an update)…"
  # Create the environment once; on updates (pyproject.toml changed, e.g. a new dependency)
  # just install into the existing one (uv venv on an existing folder may ask to replace it).
  if [ ! -x "$APP_DIR/.venv/bin/python" ]; then
    uv venv --python 3.12 "$APP_DIR/.venv" >>"$APP_DIR/.setup.log" 2>&1 \
      || fail "couldn't create the Python environment."
  fi
  uv pip install --python "$APP_DIR/.venv/bin/python" -e "$APP_DIR" static-ffmpeg >>"$APP_DIR/.setup.log" 2>&1 \
    || fail "couldn't install SlidePull's Python packages."
  touch "$APP_DIR/.venv/.installed"
fi

# 3. ffmpeg + ffprobe: use the Mac's own if it has them, otherwise fetch a private copy.
if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  say_step "Getting ffmpeg (first run only)…"
  "$APP_DIR/.venv/bin/python" - >>"$APP_DIR/.setup.log" 2>&1 <<'PY'
import os, sys
from static_ffmpeg import run
ffmpeg, ffprobe = run.get_or_fetch_platform_executables_else_raise()
bindir = os.path.join(sys.prefix, "bin")
for src, name in ((ffmpeg, "ffmpeg"), (ffprobe, "ffprobe")):
    dst = os.path.join(bindir, name)
    if os.path.lexists(dst):
        os.remove(dst)
    os.symlink(src, dst)
print("ffmpeg ready:", ffmpeg)
PY
  if ! command -v ffmpeg >/dev/null 2>&1 && command -v brew >/dev/null 2>&1; then
    say_step "Trying Homebrew for ffmpeg instead…"
    brew install ffmpeg >>"$APP_DIR/.setup.log" 2>&1 || true
  fi
fi
command -v ffmpeg >/dev/null 2>&1 || fail "ffmpeg still isn't available."

# 4. Free port.
while lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; do PORT=$((PORT + 1)); done

say_step "Starting SlidePull at http://127.0.0.1:$PORT"
echo "Keep this window open while you use SlidePull. Close it (or press Ctrl+C) to stop."
echo "Phone access is on: the first time, macOS may ask whether to allow incoming connections. Click Allow."
( for _ in $(seq 1 40); do
    if curl -fs "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1; then open "http://127.0.0.1:$PORT"; exit 0; fi
    sleep 0.5
  done ) &
# --host 0.0.0.0: phones on the same Wi-Fi can connect too, but only with the private
# access key in the phone link (printed below by SlidePull and shown on its home page).
exec "$APP_DIR/.venv/bin/slidepull" serve --host 0.0.0.0 --port "$PORT" --data-dir "$APP_DIR/data"
