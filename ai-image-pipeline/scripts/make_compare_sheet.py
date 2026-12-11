#!/usr/bin/env python3
"""把多组图片拼成一张对比图（每组一行）。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--items", required=True, help='JSON: [{"label":"","images":[...]}]')
    parser.add_argument("--out", required=True)
    parser.add_argument("--height", type=int, default=900)
    args = parser.parse_args()

    items = json.loads(Path(args.items).read_text(encoding="utf-8")) \
        if Path(args.items).is_file() else json.loads(args.items)
    font = ImageFont.load_default()
    rows = []
    for item in items:
        imgs = []
        for p in item.get("images", []):
            path = Path(p)
            if not path.is_file():
                continue
            im = Image.open(path).convert("RGB")
            im = im.resize(
                (max(1, int(im.width * args.height / im.height)), args.height),
                Image.LANCZOS,
            )
            imgs.append(im)
        if not imgs:
            continue
        gap = 12
        width = sum(im.width for im in imgs) + gap * (len(imgs) - 1)
        row = Image.new("RGB", (width, args.height + 36), (255, 255, 255))
        x = 0
        for im in imgs:
            row.paste(im, (x, 36))
            x += im.width + gap
        ImageDraw.Draw(row).text(
            (8, 10), item.get("label", ""), fill=(20, 20, 20), font=font,
        )
        rows.append(row)

    if not rows:
        raise SystemExit("没有可拼的图片")
    gap = 12
    width = max(r.width for r in rows)
    height = sum(r.height for r in rows) + gap * (len(rows) - 1)
    sheet = Image.new("RGB", (width, height), (238, 238, 238))
    y = 0
    for row in rows:
        sheet.paste(row, (0, y))
        y += row.height + gap
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(out, quality=92)
    print(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
