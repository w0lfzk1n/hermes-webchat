#!/usr/bin/env python3
"""Build the webchat icon set from a source render.

Recolours the render to the UI palette (mint on near-black teal) and drops the
fine internal linework so the mark stays readable at 16/32 px.

    python tools/make_icon.py path/to/render.png [--out ui]
"""
import argparse
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

BG = (5, 16, 15)        # --bg
GLYPH = (46, 230, 168)  # --accent
INSET = 0.10            # margin around the glyph inside the square


def mask_from_render(path: Path) -> Image.Image:
    gray = Image.open(path).convert("L")
    a = np.asarray(gray, dtype=np.uint8)

    # the emblem sits inside a dark disc: use the dark region as the frame
    dark = a < 120
    ys, xs = np.where(dark)
    crop = a[ys.min():ys.max() + 1, xs.min():xs.max() + 1]

    # inside the disc the glyph is the light part
    glyph = (crop > 135).astype(np.uint8) * 255

    # the crop's bounding box also contains the page background in its corners —
    # clip everything outside the disc, otherwise the corners become glyph
    ch, cw = glyph.shape
    yy, xx = np.ogrid[:ch, :cw]
    cy, cx = ch / 2.0, cw / 2.0
    r = min(ch, cw) / 2.0 * 0.94
    inside = ((yy - cy) ** 2 + (xx - cx) ** 2) <= r * r
    glyph = np.where(inside, glyph, 0).astype(np.uint8)

    m = Image.fromarray(glyph, mode="L")

    # kill hairline details: median then a light blur + re-threshold
    m = m.filter(ImageFilter.MedianFilter(7))
    m = m.filter(ImageFilter.GaussianBlur(2.2))
    m = m.point(lambda v: 255 if v > 128 else 0)
    return m


def square(mask: Image.Image, size: int) -> Image.Image:
    """Center the glyph on a transparent square canvas."""
    bbox = mask.getbbox()
    if bbox:
        mask = mask.crop(bbox)
    inner = int(size * (1 - 2 * INSET))
    w, h = mask.size
    scale = min(inner / w, inner / h)
    mask = mask.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.LANCZOS)
    canvas = Image.new("L", (size, size), 0)
    canvas.paste(mask, ((size - mask.width) // 2, (size - mask.height) // 2))
    return canvas


def compose(mask: Image.Image, size: int, rounded: bool = True) -> Image.Image:
    """Mint glyph on a rounded dark square (RGBA)."""
    m = square(mask, size)
    # thicken the glyph at tiny sizes so it does not wash out
    if size <= 48:
        m = m.filter(ImageFilter.MaxFilter(3))
    img = Image.new("RGBA", (size, size), BG + (255,))
    if rounded:
        r = max(4, int(size * 0.22))
        alpha = Image.new("L", (size, size), 0)
        ImageDraw.Draw(alpha).rounded_rectangle([0, 0, size - 1, size - 1], radius=r, fill=255)
        img.putalpha(alpha)
    img.paste(Image.new("RGBA", (size, size), GLYPH + (255,)), (0, 0), m)
    return img


def main() -> None:
    ap = argparse.ArgumentParser(description="Build the webchat icon set from a source render.")
    ap.add_argument("src", type=Path, help="source render (dark disc with a light glyph)")
    ap.add_argument("--out", type=Path, default=Path(__file__).resolve().parent.parent / "ui",
                    help="icon output directory (default: ../ui)")
    args = ap.parse_args()
    out: Path = args.out
    mask = mask_from_render(args.src)
    out.mkdir(parents=True, exist_ok=True)
    for s, name in ((512, "icon-512.png"), (192, "icon-192.png"), (180, "apple-touch-icon.png"),
                    (64, "icon-64.png"), (32, "icon-32.png")):
        compose(mask, s).save(out / name)
    compose(mask, 256).save(out / "icon.png")

    ico = [compose(mask, s, rounded=False).convert("RGBA") for s in (16, 32, 48)]
    ico[0].save(out / "favicon.ico", format="ICO",
                sizes=[(16, 16), (32, 32), (48, 48)], append_images=ico[1:])
    for p in sorted(out.glob("icon*.png")) + [out / "apple-touch-icon.png", out / "favicon.ico"]:
        print(f"{p.name:24s} {p.stat().st_size:7d} B")


if __name__ == "__main__":
    main()
