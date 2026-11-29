#!/usr/bin/env python3
"""Turn a portrait photo into the ASCII art shown on the profile card.

    pip install pillow numpy
    python tools/make_ascii.py photo.jpg --crop 65 4 375 429 --out draft.txt --preview draft.png

Each character is picked by shape, not just brightness: every cell of the photo
is compared against the rendered bitmap of every candidate glyph, so strokes
such as / \\ | _ follow the edges in the picture. Dark areas of the photo become
dense characters and the plain backdrop is dropped.

The result is a draft. The ascii.txt in this repo came from the command above
(the crop keeps the 38:25 character grid in proportion: width / height = 0.73)
and then had the glasses and eyes redrawn by hand in rows 9-12, because thin
frames, brows and shadows blur together at this size. Write to a new file and
copy over what you like rather than overwriting ascii.txt.

One-off helper: the GitHub Action never runs this, it only reads ascii.txt.
"""
import argparse

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

# Cell geometry mirrors the SVG (9.6 x 20 px per character), scaled by 1.25.
CELL_W, CELL_H = 12, 25
FONT_PX = 21.8
BASELINE = 19.4
SUB_W, SUB_H = 4, 5  # feature grid per cell
CHARS = "".join(chr(c) for c in range(33, 127) if chr(c) not in "`\\<>&")


def subject_mask(rgb, chroma_min, luma_max):
    """True where the pixel belongs to the person rather than the plain wall.

    The wall is neutral and mid-bright; skin is colourful, hair and clothes dark.
    """
    a = np.asarray(rgb).astype(np.int16)
    chroma = a.max(axis=2) - a.min(axis=2)
    luma = (a * np.array([0.299, 0.587, 0.114])).sum(axis=2)
    raw = (chroma > chroma_min) | (luma < luma_max)
    m = Image.fromarray((raw * 255).astype(np.uint8))
    m = m.filter(ImageFilter.MedianFilter(7))
    m = m.filter(ImageFilter.MinFilter(5)).filter(ImageFilter.MaxFilter(5))  # drop specks
    # Fill holes (e.g. glare on glasses): whatever the outside cannot reach is subject.
    w, h = m.size
    pad = Image.new("L", (w + 2, h + 2), 0)
    pad.paste(m, (1, 1))
    ImageDraw.floodfill(pad, (0, 0), 128)
    filled = np.asarray(pad)[1:-1, 1:-1] != 128
    return filled


def darkness_map(rgb, mask, local, gamma):
    """0..1 ink map: dark pixels -> 1, with the backdrop forced to 0."""
    g = np.asarray(rgb.convert("L")).astype(np.float32) / 255.0
    d = 1.0 - g
    inside = d[mask]
    lo, hi = np.percentile(inside, [1, 99])
    d = np.clip((d - lo) / max(hi - lo, 1e-6), 0, 1)
    if local > 0:  # local contrast so hair, beard and fabric keep some texture
        img = Image.fromarray((d * 255).astype(np.uint8))
        blur = np.asarray(img.filter(ImageFilter.GaussianBlur(14))).astype(np.float32) / 255.0
        d = np.clip(d + local * (d - blur), 0, 1)
    d = d ** gamma
    d = 0.10 + 0.90 * d  # the lightest skin still leaves a faint mark
    d[~mask] = 0.0
    return d


def cell_features(img_f):
    """Box-average an image (H x W float) into SUB_H x SUB_W features per cell."""
    h, w = img_f.shape
    rows, cols = h // CELL_H, w // CELL_W
    sh, sw = CELL_H // SUB_H, CELL_W // SUB_W
    a = img_f[: rows * CELL_H, : cols * CELL_W]
    a = a.reshape(rows, SUB_H, sh, cols, SUB_W, sw).mean(axis=(2, 5))
    return a.transpose(0, 2, 1, 3).reshape(rows, cols, SUB_H * SUB_W)


def glyph_bank(font_path):
    font = ImageFont.truetype(font_path, FONT_PX)
    feats = []
    for ch in CHARS:
        im = Image.new("L", (CELL_W, CELL_H), 0)
        ImageDraw.Draw(im).text((0, BASELINE), ch, fill=255, font=font, anchor="ls")
        im = im.filter(ImageFilter.GaussianBlur(1.2))
        feats.append(cell_features(np.asarray(im).astype(np.float32) / 255.0)[0, 0])
    return np.array(feats)  # (n_chars, SUB_H*SUB_W)


def to_ascii(photo, cols, rows, crop, font_path, chroma_min, luma_max, local, gamma, tone):
    rgb = Image.open(photo).convert("RGB")
    if crop:
        rgb = rgb.crop(crop)
    rgb = rgb.resize((cols * CELL_W, rows * CELL_H), Image.LANCZOS)
    mask = subject_mask(rgb, chroma_min, luma_max)
    dark = darkness_map(rgb, mask, local, gamma)

    bank = glyph_bank(font_path)
    ink = bank.mean(axis=1)
    target = cell_features(dark) * np.percentile(ink, 97) * 1.9  # photo ink -> glyph ink scale
    target = np.minimum(target, bank.max())
    coverage = cell_features(mask.astype(np.float32)).mean(axis=2)

    lines = []
    for r in range(rows):
        line = ""
        for c in range(cols):
            t = target[r, c]
            if coverage[r, c] < 0.18 or t.mean() < 0.012:
                line += " "
                continue
            shape = ((bank - t) ** 2).sum(axis=1)
            density = (ink - t.mean()) ** 2 * t.size
            line += CHARS[int(np.argmin(shape + tone * density))]
        lines.append(line.rstrip())
    return lines, dark


def preview(lines, cols, rows, font_path, path, fg="#c9d1d9", bg="#161b22"):
    font = ImageFont.truetype(font_path, FONT_PX)
    im = Image.new("RGB", (cols * CELL_W + 24, rows * CELL_H + 24), bg)
    d = ImageDraw.Draw(im)
    for r, line in enumerate(lines):
        for c, ch in enumerate(line):
            d.text((12 + c * CELL_W, 12 + r * CELL_H + BASELINE), ch, fill=fg, font=font, anchor="ls")
    im.save(path)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("photo")
    p.add_argument("--out", default="draft.txt")
    p.add_argument("--cols", type=int, default=38)
    p.add_argument("--rows", type=int, default=25)
    p.add_argument("--crop", type=int, nargs=4, metavar=("L", "T", "R", "B"), help="crop box in photo pixels")
    p.add_argument("--font", default="C:/Windows/Fonts/consola.ttf", help="monospace .ttf used to judge glyph shapes")
    p.add_argument("--chroma-min", type=float, default=25, help="pixels more colourful than this are subject")
    p.add_argument("--luma-max", type=float, default=95, help="pixels darker than this are subject")
    p.add_argument("--local", type=float, default=1.4, help="local contrast boost")
    p.add_argument("--gamma", type=float, default=1.9, help=">1 lightens mid-tones, <1 darkens them")
    p.add_argument("--tone", type=float, default=0.6, help="weight of overall density vs. shape")
    p.add_argument("--preview", help="write a PNG rendering of the result")
    p.add_argument("--debug", help="write the ink map as PNG")
    a = p.parse_args()

    lines, dark = to_ascii(a.photo, a.cols, a.rows, a.crop, a.font, a.chroma_min, a.luma_max, a.local, a.gamma, a.tone)
    with open(a.out, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines) + "\n")
    if a.preview:
        preview(lines, a.cols, a.rows, a.font, a.preview)
    if a.debug:
        Image.fromarray((dark * 255).astype(np.uint8)).save(a.debug)
    print("\n".join(lines))


if __name__ == "__main__":
    main()
