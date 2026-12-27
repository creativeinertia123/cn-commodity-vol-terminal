#!/usr/bin/env python3
"""Build black-background Calibri RB multi-resolution Windows icon.

On Windows uses native C:/Windows/Fonts/calibri.ttf (or calibrib.ttf). On Linux
uses Carlito-Bold (metric-compatible with Calibri) only when Calibri is absent.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

CANDIDATE_FONTS = [
    "C:/Windows/Fonts/calibri.ttf", "C:/Windows/Fonts/calibrib.ttf",
    "/usr/share/fonts/truetype/crosextra/Carlito-Bold.ttf",
    "/usr/share/fonts/truetype/crosextra/Carlito-Regular.ttf",
]


def find_font() -> tuple[str, bool]:
    for f in CANDIDATE_FONTS:
        if Path(f).exists():
            native = f.lower().endswith(("calibri.ttf", "calibrib.ttf"))
            return f, native
    raise FileNotFoundError("No Calibri or Carlito font file found for icon generation")


def make_icon(out: Path, preview: Path | None = None) -> dict:
    font_path, native_calibri = find_font()
    S = 1024
    im = Image.new("RGBA", (S, S), (0, 0, 0, 255))
    draw = ImageDraw.Draw(im)
    # Fit 'RB' to roughly 72% of icon width, visually centred.
    font = ImageFont.truetype(font_path, 560)
    bbox = draw.textbbox((0, 0), "RB", font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    target_w = S * 0.70
    size = int(560 * target_w / max(tw, 1))
    font = ImageFont.truetype(font_path, size)
    bbox = draw.textbbox((0, 0), "RB", font=font)
    tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
    x = (S - tw) / 2.0 - bbox[0]
    y = (S - th) / 2.0 - bbox[1]
    draw.text((x, y), "RB", font=font, fill=(255, 255, 255, 255))
    out.parent.mkdir(parents=True, exist_ok=True)
    im.save(out, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    if preview:
        im.resize((256, 256), Image.Resampling.LANCZOS).save(preview)
    return {"icon": str(out), "font_used": font_path, "native_calibri_font_file": native_calibri,
            "background": "#000000", "foreground": "#FFFFFF", "letters": "RB",
            "bytes": out.stat().st_size}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("desktop/CnVolTerminal/rb_icon.ico"))
    ap.add_argument("--preview", type=Path, default=None)
    args = ap.parse_args()
    print(json.dumps(make_icon(args.out, args.preview), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
