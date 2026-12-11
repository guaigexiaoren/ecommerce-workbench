#!/usr/bin/env python3
"""把模特图的人脸糊掉，作为"仅保留头型/光影、不保留身份"的换脸底图。

只写新文件，原图不动。检测失败时可用 --manual-box 手动给框。
用 .venv-face/bin/python 运行。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps
from insightface.app import FaceAnalysis


def load_bgr(path: Path) -> np.ndarray | None:
    try:
        im = Image.open(path)
        im = ImageOps.exif_transpose(im).convert("RGB")
    except OSError:
        return None
    return cv2.cvtColor(np.array(im), cv2.COLOR_RGB2BGR)


def inner_face_polygon(face, expand: float) -> np.ndarray:
    kps = np.asarray(face.kps, dtype=np.float32)
    center = kps.mean(axis=0)
    hull = cv2.convexHull(kps)
    scaled = center + (hull - center) * float(expand)
    return scaled.reshape(-1, 2)


def mask_one(img: np.ndarray, face, expand: float, feather: float,
             blur_factor: float = 0.55) -> np.ndarray:
    h, w = img.shape[:2]
    x1, y1, x2, y2 = [float(v) for v in face.bbox]
    face_w = max(8.0, x2 - x1)
    poly = inner_face_polygon(face, expand)
    mask = np.zeros((h, w), dtype=np.uint8)
    cv2.fillConvexPoly(mask, np.round(poly).astype(np.int32), 255)

    kernel = max(31, int(face_w * float(blur_factor)))
    if kernel % 2 == 0:
        kernel += 1
    blurred = cv2.GaussianBlur(img, (kernel, kernel), 0)

    soft = cv2.GaussianBlur(mask, (0, 0), max(3.0, feather))
    alpha = (soft.astype(np.float32) / 255.0)[:, :, None]
    return (img.astype(np.float32) * (1 - alpha) + blurred * alpha).astype(np.uint8)


def mask_pixel(img: np.ndarray, face, expand: float, feather: float,
               block: int = 12) -> np.ndarray:
    h, w = img.shape[:2]
    x1, y1, x2, y2 = [float(v) for v in face.bbox]
    poly = inner_face_polygon(face, expand)
    mask = np.zeros((h, w), dtype=np.uint8)
    cv2.fillConvexPoly(mask, np.round(poly).astype(np.int32), 255)
    ys, xs = np.where(mask > 0)
    if len(xs) == 0:
        return img
    bx1, bx2 = int(xs.min()), int(xs.max()) + 1
    by1, by2 = int(ys.min()), int(ys.max()) + 1
    crop = img[by1:by2, bx1:bx2]
    small = cv2.resize(crop, (int(block), int(block)), interpolation=cv2.INTER_AREA)
    pix = cv2.resize(small, (bx2 - bx1, by2 - by1), interpolation=cv2.INTER_NEAREST)
    out = img.copy()
    soft = cv2.GaussianBlur(mask, (0, 0), max(2.0, feather))
    alpha = (soft.astype(np.float32) / 255.0)[:, :, None]
    region = out[by1:by2, bx1:bx2].astype(np.float32)
    pix_f = pix.astype(np.float32)
    a = alpha[by1:by2, bx1:bx2]
    out[by1:by2, bx1:bx2] = (region * (1 - a) + pix_f * a).astype(np.uint8)
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--in", dest="src", required=True)
    parser.add_argument("--out", required=True)
    parser.add_argument("--meta", default="")
    parser.add_argument("--mode", choices=("blur", "pixel"), default="blur")
    parser.add_argument("--expand", type=float, default=1.35)
    parser.add_argument("--feather", type=float, default=9.0)
    parser.add_argument("--blur-factor", type=float, default=0.55)
    parser.add_argument("--pixel-block", type=int, default=12)
    parser.add_argument("--manual-box", default="", help="x1,y1,x2,y2")
    parser.add_argument("--det-size", type=int, default=1024)
    args = parser.parse_args()

    src = Path(args.src)
    img = load_bgr(src)
    if img is None:
        print(f"读不了图片：{src}", file=sys.stderr)
        return 2

    faces = []
    if args.manual_box:
        x1, y1, x2, y2 = [float(v) for v in args.manual_box.split(",")]

        class _Box:
            bbox = np.array([x1, y1, x2, y2], dtype=np.float32)
            kps = np.array([
                [x1 + (x2 - x1) * 0.32, y1 + (y2 - y1) * 0.38],
                [x1 + (x2 - x1) * 0.68, y1 + (y2 - y1) * 0.38],
                [x1 + (x2 - x1) * 0.50, y1 + (y2 - y1) * 0.55],
                [x1 + (x2 - x1) * 0.35, y1 + (y2 - y1) * 0.75],
                [x1 + (x2 - x1) * 0.65, y1 + (y2 - y1) * 0.75],
            ], dtype=np.float32)
            det_score = 0.0

        faces = [_Box()]
    else:
        app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
        app.prepare(ctx_id=-1, det_size=(args.det_size, args.det_size))
        faces = list(app.get(img))

    if not faces:
        meta = {"ok": False, "reason": "no_face", "src": str(src)}
        print(json.dumps(meta, ensure_ascii=False))
        if args.meta:
            Path(args.meta).write_text(
                json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
            )
        return 2

    out = img
    boxes = []
    for face in faces:
        if args.mode == "pixel":
            out = mask_pixel(out, face, args.expand, args.feather, args.pixel_block)
        else:
            out = mask_one(out, face, args.expand, args.feather, args.blur_factor)
        boxes.append({
            "bbox": [round(float(v), 1) for v in face.bbox],
            "det_score": round(float(getattr(face, "det_score", 0.0) or 0.0), 4),
        })

    dst = Path(args.out)
    dst.parent.mkdir(parents=True, exist_ok=True)
    cv2.imwrite(str(dst), out, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
    meta = {
        "ok": True,
        "src": str(src),
        "out": str(dst),
        "mode": args.mode,
        "expand": args.expand,
        "faces": boxes,
        "size": [img.shape[1], img.shape[0]],
    }
    print(json.dumps(meta, ensure_ascii=False))
    if args.meta:
        Path(args.meta).write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
