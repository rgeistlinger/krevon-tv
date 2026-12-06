"""Makes packaging/icons/krevon.ico from krevon.png (2026-11-29).

krevon.png is the artwork: a full square, edge to edge (the same artwork as
the Mac player). Shown as it is, the desktop and Start menu icon was a hard
square, so the icon is drawn as a rounded tile with clear corners and a
small margin, in every size Windows asks for.

    python3 packaging/icons/make_ico.py
"""
import os
from PIL import Image, ImageDraw

HERE = os.path.dirname(os.path.abspath(__file__))
SIZES = (16, 24, 32, 48, 64, 128, 256)
SS = 4  # drawn this many times larger, then scaled down, for smooth edges


def tile(size: int, art: Image.Image) -> Image.Image:
    # Small icons get less margin and rounder-looking corners need fewer
    # pixels, so both scale with the size.
    margin = 0 if size <= 24 else max(1, round(size * 0.04))
    inner = size - 2 * margin
    big = inner * SS
    mask = Image.new("L", (big, big), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, big - 1, big - 1), radius=round(big * 0.2), fill=255)
    mask = mask.resize((inner, inner), Image.LANCZOS)
    piece = art.resize((inner, inner), Image.LANCZOS)
    piece.putalpha(mask)
    out = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    out.alpha_composite(piece, (margin, margin))
    return out


def main() -> None:
    art = Image.open(os.path.join(HERE, "krevon.png")).convert("RGBA")
    images = [tile(s, art) for s in SIZES]
    images[-1].save(os.path.join(HERE, "krevon.ico"), format="ICO",
                    sizes=[(s, s) for s in SIZES], append_images=images[:-1])
    print("krevon.ico:", ", ".join(str(s) for s in SIZES))


if __name__ == "__main__":
    main()
