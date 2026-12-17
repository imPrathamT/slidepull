# PyInstaller spec for the SlidePull desktop app (onedir, windowed).
#
#   pyinstaller --noconfirm packaging/slidepull.spec
#
# Put ffmpeg + ffprobe (for the target OS) in packaging/bin/ first; they ship inside the app
# (bin/ next to the other bundled files, found by slidepull.core.probe.find_tool).
# Output: dist/SlidePull/ (Windows, Linux) and dist/SlidePull.app (macOS).
import os
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

HERE = Path(SPECPATH)            # noqa: F821  (defined by PyInstaller)
ROOT = HERE.parent
APP_NAME = "SlidePull"
BUNDLE_ID = "app.slidepull.desktop"


def _version():
    for line in (ROOT / "slidepull" / "__init__.py").read_text().splitlines():
        if line.startswith("__version__"):
            return line.split("=", 1)[1].strip().strip("\"'")
    return "0.0.0"


VERSION = _version()

datas = [(str(ROOT / "slidepull" / "web" / "static"), "slidepull/web/static")]
binaries = []
bin_dir = HERE / "bin"
for name in ("ffmpeg", "ffprobe", "ffmpeg.exe", "ffprobe.exe"):
    if (bin_dir / name).is_file():
        binaries.append((str(bin_dir / name), "bin"))
if not binaries and os.environ.get("SLIDEPULL_REQUIRE_FFMPEG") == "1":
    raise SystemExit("packaging/bin/ has no ffmpeg/ffprobe (SLIDEPULL_REQUIRE_FFMPEG=1)")

hiddenimports = (
    collect_submodules("uvicorn")
    + collect_submodules("slidepull")
    + collect_submodules("pptx")
    + ["fastapi", "starlette", "segno", "img2pdf", "m3u8", "python_multipart", "multipart",
       "anyio._backends._asyncio", "h11", "PIL.Image", "lxml", "lxml.etree", "lxml._elementpath",
       "xlsxwriter"]
)
datas += collect_data_files("pptx")   # python-pptx's default template (default.pptx) and XML parts
try:  # the native window (optional: without it the app opens the browser)
    hiddenimports += collect_submodules("webview")
    datas += collect_data_files("webview")
except Exception:
    pass

excludes = ["tkinter", "matplotlib", "pytest", "IPython", "notebook", "scipy", "pandas"]

icon = None
if sys.platform == "darwin":
    icon = str(HERE / "icon.icns")
elif sys.platform.startswith("win"):
    icon = str(HERE / "icon.ico")

a = Analysis(  # noqa: F821
    [str(HERE / "slidepull_app.py")],
    pathex=[str(ROOT)],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=excludes,
    noarchive=False,
    # python-pptx finds its templates as pptx/oxml/../templates/*.xml: keep the package as real
    # files on disk so that folder exists in the bundle.
    module_collection_mode={"pptx": "py"},
)
pyz = PYZ(a.pure)  # noqa: F821
exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    console=False,
    windowed=True,
    icon=icon,
    disable_windowed_traceback=False,
    argv_emulation=False,
    codesign_identity=None,
    entitlements_file=None,
)
coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name=APP_NAME,
)
if sys.platform == "darwin":
    app = BUNDLE(  # noqa: F821
        coll,
        name=f"{APP_NAME}.app",
        icon=icon,
        bundle_identifier=BUNDLE_ID,
        version=VERSION,
        info_plist={
            "CFBundleName": APP_NAME,
            "CFBundleDisplayName": APP_NAME,
            "CFBundleShortVersionString": VERSION,
            "CFBundleVersion": VERSION,
            "NSHighResolutionCapable": True,
            "LSMinimumSystemVersion": "11.0",
            "LSApplicationCategoryType": "public.app-category.productivity",
            "NSLocalNetworkUsageDescription": (
                "SlidePull lets your phone on the same Wi-Fi open it, so you can use SlidePull from "
                "your iPhone while it runs on this Mac. Phones need the private link shown in the app."
            ),
            "NSAppTransportSecurity": {"NSAllowsLocalNetworking": True},
        },
    )
