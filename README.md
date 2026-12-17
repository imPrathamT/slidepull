# SlidePull

Turn **your own** webinar recording into an MP4, then pull out just the slides as
full-resolution images and a PDF or a PowerPoint (.pptx). Any recording works: a stream link (HLS `.m3u8`, DASH `.mpd`), a
direct video link, or a video file (MP4, MOV, WebM, MKV, AVI, FLV, WMV, MPEG-TS, 3GP, OGV…).

1. **Save the video**: give SlidePull a link or a video file. It works out what it is from
   the content (not the name) and saves one `.mp4` that plays in any browser:
   - Streams and H.264 videos are copied as they are, so it's fast and keeps the original quality.
   - Other formats (HEVC, AV1, VP9 WebM, old AVI/FLV/WMV/MPEG-2…) are converted to H.264 + AAC,
     so the video plays in every browser and on every phone.
   - AES-128 encrypted HLS streams, master playlists with several qualities, separate audio
     tracks, DASH manifests and links that need your login cookie all work.
2. **Extract slides**: SlidePull watches the video for slide changes and saves every slide
   as `slide_001.png`, `slide_002.png`, … plus `slides.pdf` (one page per slide) and
   `slides.json` (timestamps). The speaker's video (a corner tile, a box or strip beside the
   slide), an animated background around the slide, the mouse cursor and fades between
   slides are ignored automatically. The few slides it isn't sure about are marked **Check**
   so a person can confirm them in the review screen.

> **Only for recordings you own or have the right to download.** SlidePull does not and
> will not get around DRM. Streams protected with Widevine, FairPlay or PlayReady
> (HLS `SAMPLE-AES`, DASH `ContentProtection`/CENC) are refused with a clear message;
> download the recording from your webinar platform instead.

---

## Download the app

| Your computer | Download |
|---|---|
| Mac with Apple silicon (M1 or newer) | [SlidePull-mac-apple-silicon.dmg](../../releases/latest/download/SlidePull-mac-apple-silicon.dmg) |
| Mac with an Intel processor | [SlidePull-mac-intel.dmg](../../releases/latest/download/SlidePull-mac-intel.dmg) |
| Windows 10 / 11 | [SlidePull-Setup.exe](../../releases/latest/download/SlidePull-Setup.exe) (installer) or [SlidePull-windows.zip](../../releases/latest/download/SlidePull-windows.zip) |

(Full links: `https://github.com/<owner>/<repo>/releases/latest/download/<file>`.)

* **Mac**: open the DMG and drag **SlidePull** onto **Applications**. The app isn't notarized
  by Apple yet, so the first time macOS will refuse to open it. Click **Done**, then open
  **System Settings → Privacy & Security**, scroll down and click **Open Anyway** next to
  SlidePull, and confirm. You only do this once. (On macOS 14 or older you can instead
  right-click the app, choose **Open**, then **Open** again.)
  macOS may also ask whether SlidePull may find devices on your local network or accept
  incoming connections. Allow it if you want to use SlidePull from your phone.
* **Windows**: run the installer (or unzip and open `SlidePull.exe`). Windows Firewall may ask
  about network access: allow it on private networks for phone access. SlidePull uses the
  Microsoft Edge WebView2 runtime (built into Windows 11). Without it, SlidePull opens in your
  browser instead.

SlidePull opens in its own window, with ffmpeg built in, so there's nothing else to install.
**Download PDF / ZIP / MP4** asks where to save, and **More → Show in Finder / Explorer** opens
the files. Your recordings are kept in `~/Library/Application Support/SlidePull` (Mac),
`%APPDATA%\SlidePull` (Windows) or `~/.local/share/SlidePull` (Linux), with a log file
`slidepull.log`. Opening SlidePull again while it's running brings its window to the front.
Closing the window quits SlidePull.

## From source on a Mac: double-click to start

Double-click **Start SlidePull.command** in this folder. The first time, it sets itself up
(Python and ffmpeg, kept inside this folder, no admin password) in a minute or two, then
opens SlidePull in your browser. Later starts take seconds. Keep the Terminal window open
while you use it; close it to stop SlidePull. Your jobs are saved in the `data` folder.

## On your iPhone (SlidePull keeps running on the Mac)

The Mac launcher turns on phone access. Your phone must be on the same Wi-Fi as the Mac.

1. On the Mac, SlidePull's home page shows **Use on your phone**: a link and a QR code. The
   Terminal window prints the link too.
2. On the iPhone, scan the code with the Camera, or open the link in **Safari**.
3. Tap **Share → Add to Home Screen**. SlidePull now opens like an app.

The link contains a private access key. Anything that isn't the Mac itself needs this key once;
after that the device remembers it for a year. Only open the link on your own devices. To lock
out every phone, delete `data/access_key` and restart; a new key and link are made.
The first time, macOS may ask whether "python" may accept incoming network connections. Click
**Allow**, or phones can't connect.

From the command line: `slidepull serve --host 0.0.0.0` enables phone access and prints the link.
The default `--host 127.0.0.1` is "this computer only".

## Install

Requirements: Python 3.11+ and [ffmpeg](https://ffmpeg.org/download.html) (`ffmpeg` and
`ffprobe` on your `PATH`).

```bash
# macOS:   brew install ffmpeg
# Ubuntu:  sudo apt install ffmpeg
pip install .            # from this folder; installs the `slidepull` command
```

## Use it in the browser (easiest)

```bash
slidepull serve                    # then open http://localhost:8000
```

* **Home**: one box. Paste the link (or the whole chat message / email text it came in:
  SlidePull picks the link out) or drop / choose a video file, and press **Get the slides**.
  **More options** holds **Save slides as: PDF / PowerPoint / Both** (remembered on this
  device), "Only save the video" and "This link needs my login".
  When it's done you see the result first: the number of slides, **Download PDF**, images (ZIP),
  video (MP4) and **Review slides**. While it works, progress shows four steps (check the
  recording → save the video → find the slides → make the PDF) with the recording's length, the
  time so far and, while saving, about how long is left.
* **Review** (`/jobs/<id>`): the same result at the top, then the video with previous / next
  slide buttons and a timeline (a marker per slide; amber = needs a look). The slide list is on
  the right (a swipeable strip on phones). Use **+ Add slide** at the current time and **Remove
  this slide** to edit. When SlidePull wasn't sure about a slide it asks "Not sure this is a new
  slide." with **Keep it** / **Remove it** (or **Keep all**). Click the title to rename the
  recording. **Download PDF** (or **Download PowerPoint**, whichever you chose) is the main
  button. The other format, images (ZIP), video (MP4) and delete are under **More**.
  **Advanced** has the sensitivity slider and **Run again**. A note under the timeline says
  which moving areas were ignored. Keyboard: ←/→ previous/next slide, space play/pause.
* Works on phones (360 px and up) and desktops.

Options for `serve`: `--host 127.0.0.1 --port 8000 --data-dir ./slidepull-data --workers 2`
(`--host 0.0.0.0` = phones on the same Wi-Fi may connect too, with the access key; see above).
Environment variables: `SLIDEPULL_DATA_DIR` (where jobs are stored, default `./slidepull-data`),
`SLIDEPULL_WORKERS` (jobs processed in parallel, default 2),
`SLIDEPULL_MAX_UPLOAD_BYTES` (default 5 GB).

## Use it from the command line

```bash
# 1. stream -> mp4
slidepull convert "https://cdn.example.com/webinar/master.m3u8" -o webinar.mp4
slidepull convert "https://…/master.m3u8" -o webinar.mp4 -H "Cookie: session=abc123"

# 2. mp4 -> slides (PNGs, slides.pdf, slides.json in the folder)
slidepull slides webinar.mp4 -o webinar-slides

# both in one go (writes OUT_DIR/video.mp4, OUT_DIR/slides/…, OUT_DIR/slides.zip)
slidepull run "https://…/master.m3u8" -o webinar
slidepull run recording.webm -o webinar          # any video file or link works
```

Slide options (for `slides` and `run`):

| flag | default | meaning |
|---|---|---|
| `--sensitivity 0.5` | 0.5 | 0..1, higher finds more (smaller) changes |
| `--sample-fps 1` | 1 | frames analysed per second |
| `--min-stable 1.5` | 1.5 | seconds a picture must stay unchanged to count as a slide |
| `--no-dedupe` | off | keep a slide that is shown again later (presenter went back) |
| `--no-auto-mask` | off | don't auto-ignore live video / animated areas (webcam, moving background) |
| `--ignore x,y,w,h …` | – | regions to ignore, as fractions of the frame (repeatable) |
| `--crop x,y,w,h` | – | only look at (and export) this part of the frame |
| `--require-slides` | off | fail (exit 6) if no slide is found |
| `--format pdf\|pptx\|both` | pdf | save the slides as a PDF, a PowerPoint (.pptx) or both |

`run` also takes `-H` and `--video-only`. Add `--json` to print machine-readable results,
`-q` to hide the progress bar.

Exit codes: `0` ok · `2` bad input (not a playlist/video, missing file, bad link) ·
`3` DRM-protected · `4` access denied (link expired / needs login) · `5` conversion failed ·
`6` no slides found (only with `--require-slides`). Errors are one friendly sentence, never a
traceback (set `SLIDEPULL_DEBUG=1` to see technical details).

## Docker

```bash
docker build -t slidepull .
docker run --rm -p 8000:8000 -v "$PWD/slidepull-data:/data" slidepull
# open http://localhost:8000
```

The image is `python:3.12-slim` + ffmpeg, runs as a non-root user, keeps jobs in `/data`.
Inside Docker your browser doesn't count as "this computer", so SlidePull asks for the access
key once. Run `docker logs` on the container, take the key from the printed link, and open
`http://localhost:8000/?key=<key>`.

## HTTP API (for integrations)

| method & path | what it does |
|---|---|
| `GET /api/health` | `{"ok": true, "ffmpeg": "<version>"}` |
| `POST /api/jobs` | JSON `{"url", "headers"?, "options"?, "skip_slides"?}` or multipart `file` (+ `options`, `base_url`, `skip_slides`) → `202 {"id", "status": "queued"}` |
| `GET /api/jobs` | recent jobs, newest first (max 50) |
| `GET /api/jobs/{id}` | status: `status`, `stage`, `progress`, `message`, `error`, `error_type`, `result` |
| `GET /api/jobs/{id}/events` | the same status as Server-Sent Events until done/failed |
| `GET /api/jobs/{id}/files/{path}` | job files (`video.mp4`, `slides.zip`, `slides/slides.pdf`, …); `?download=name` to save as |
| `POST /api/jobs/{id}/redetect` | `{"options": {...}}`: re-run slide detection on the existing MP4 |
| `POST /api/jobs/{id}/slides` | `{"add": [seconds], "remove": [slide numbers], "confirm": [slide numbers], "confirm_all": bool}`: manual edits / clear "Check" flags, re-exports everything |
| `PATCH /api/jobs/{id}` | `{"title": "..."}`: rename the recording |
| `DELETE /api/jobs/{id}` | delete the job and its files |
| `GET /api/phone-link` | this computer only: phone link(s) with the access key + QR code (SVG) |
| `GET /manifest.webmanifest` | web app manifest (Add to Home Screen) |

Errors are always `{"error": "<plain-language message>"}` with status 400/404/409.
Uploaded `.m3u8` playlists or `.mpd` manifests that list their pieces by relative path need `base_url` (the folder
the playlist came from).

## How slide detection works

Frames are decoded by ffmpeg at `sample_fps`, scaled to 320 px wide grayscale (never
full-resolution, so a 60-minute 720p video takes well under 3 minutes on 2 CPU cores).
Pixels that keep changing for most of the video (a webcam tile, an animated background) are
found from statistics over the whole video and masked out. When the slide sits in a box with
live video beside it (a "stage" layout), SlidePull finds the slide's rectangle and ignores
everything outside it; otherwise it never masks more than 35 % of the frame. The video is cut into *stable runs*
(pictures that stay unchanged for `min_stable_seconds`); fades and dissolves never stay
still, so they don't create extra slides. Each stable picture is compared with the slide
on screen (changed area + mean difference, thresholds set by `sensitivity`); changes under
about 1 % of the frame (cursor, blinking caret, small badges) are ignored, while a new
bullet point counts as a new slide. Repeated slides are dropped with a 64-bit dHash +
pixel comparison, and black / blank frames are never slides. Each slide is captured from
the last moment it was stable, so the exported image is complete. Neighbouring detections that
show the same slide are merged, including a slide shown full screen and then inside the stage
(common at the start and end of webinars). **Check** means the detector is genuinely unsure: the
change was only just above the threshold, or the picture was on screen only briefly.

## Limits

* **No DRM**: Widevine / FairPlay / PlayReady / `SAMPLE-AES` streams are refused, before
  anything is downloaded. Plain AES-128 (`METHOD=AES-128`) is supported.
* Links copied from a webinar platform often expire after minutes. If you get
  "access denied", re-copy the link (and your Cookie header if needed).
* Live streams must have ended (the playlist must be complete).
* Audio-only recordings have no picture, so there are no slides (SlidePull says so).
* Smooth Streaming (`.ism`) isn't supported; download the recording instead.
* Browser-internal `blob:` links can't be used: copy the `.m3u8` / `.mpd` link from the browser's
  developer tools (Network tab) instead.
* Uploads are limited to 5 GB.
* This is a single-machine service with no user accounts. Only the computer itself, and devices
  that opened the phone link (with its access key), can use it. Plain HTTP on your Wi-Fi:
  don't enable phone access on networks you don't trust.
* Slides are found by comparing pictures; animated slides or a video playing inside a
  slide may need a manual check. Use the review screen to add or remove slides.

## Building the apps

`.github/workflows/build-apps.yml` builds the Mac (Apple silicon on `macos-14`, Intel on
`macos-15-intel`) and Windows apps on every push to `main` that touches the app, and on demand
(**Actions → Build desktop apps → Run workflow**). Each build:
- fetches ffmpeg into `packaging/bin/` (`packaging/fetch_ffmpeg.py`);
- runs `packaging/smoke_test.py` on the source;
- builds with PyInstaller (`packaging/slidepull.spec`) and smoke-tests the built app headless;
- on Mac, ad-hoc signs and makes the DMG; on Windows, makes the ZIP and the Inno Setup installer.

It then publishes everything on the `v<version>` release (currently v0.4.0), marked latest. To build by hand:
`pip install . pywebview pyinstaller static-ffmpeg && python packaging/fetch_ffmpeg.py &&
pyinstaller packaging/slidepull.spec`. From source, `slidepull-app` starts the same window app
(`pip install ".[app]"`).

## Development

```bash
pip install -e ".[test]"
python -m pytest -q
```

Layout: `slidepull/core/` is the pure library (probe, convert, slides, export, pipeline;
no web code), `slidepull/cli.py` the command line, `slidepull/api/` the FastAPI app and job
runner, `slidepull/web/static/` the no-build UI (index.html, app.js, styles.css).
