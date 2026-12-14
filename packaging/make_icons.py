"""Make packaging/icon.icns (macOS) and packaging/icon.ico (Windows) from the app icons.

    python packaging/make_icons.py

Uses Pillow only (it writes ICNS and ICO); the source PNGs are slidepull/web/static/icons/.
"""
from pathlib import Path

from PIL import Image

HERE = Path(__file__).resolve().parent
ICONS = HERE.parent / "slidepull" / "web" / "static" / "icons"


def main() -> None:
    big = Image.open(ICONS / "icon-1024.png").convert("RGBA")
    # macOS icons are a rounded square with a margin (the iOS-style source is full bleed)
    from PIL import ImageDraw
    size = 1024
    inner = int(size * 0.80)
    mask = Image.new("L", (inner, inner), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, inner - 1, inner - 1], radius=int(inner * 0.225), fill=255)
    body = big.resize((inner, inner), Image.LANCZOS)
    mac = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    mac.paste(body, ((size - inner) // 2, (size - inner) // 2), mask)
    mac.save(HERE / "icon.icns", format="ICNS")
    mac.save(HERE / "icon-mac-1024.png")
    big.save(HERE / "icon.ico", format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64),
                                                    (128, 128), (256, 256)])
    print("wrote", HERE / "icon.icns", HERE / "icon.ico")


if __name__ == "__main__":
    main()
