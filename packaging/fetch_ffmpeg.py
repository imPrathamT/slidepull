"""Put ffmpeg + ffprobe for this OS / CPU into packaging/bin/ (used by the app build).

    python packaging/fetch_ffmpeg.py

Uses the static_ffmpeg package (it downloads static builds once and caches them).
"""
import os
import shutil
import stat
import sys
from pathlib import Path

from static_ffmpeg import run

BIN = Path(__file__).resolve().parent / "bin"


def main() -> int:
    ffmpeg, ffprobe = run.get_or_fetch_platform_executables_else_raise()
    BIN.mkdir(parents=True, exist_ok=True)
    for src in (ffmpeg, ffprobe):
        dst = BIN / Path(src).name
        shutil.copy2(src, dst)
        dst.chmod(dst.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        print("copied", src, "->", dst)
    if sys.platform != "win32":
        os.system(f'"{BIN / "ffmpeg"}" -hide_banner -version | head -1')
    return 0


if __name__ == "__main__":
    sys.exit(main())
