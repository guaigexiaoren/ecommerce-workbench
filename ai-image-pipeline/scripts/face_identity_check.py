#!/usr/bin/env python3
"""ArcFace 身份相似度检查（本地、免费）。

两种用法：
  matrix  --dir <目录>                 目录内所有图两两余弦相似度
  compare --ref <正面脸> --images a,b  每张图与参考脸的相似度

只做检测和打分，不调用任何付费接口。用 .venv-face/bin/python 运行。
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

EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}
DET_SIZES = (640, 1024)  # 大头照在 640 能检出，全身图需要 1024


def load_bgr(path: Path) -> np.ndarray | None:
    try:
        im = Image.open(path)
        im = ImageOps.exif_transpose(im).convert("RGB")
    except OSError:
        return None
    return cv2.cvtColor(np.array(im), cv2.COLOR_RGB2BGR)


def pick_face(faces):
    if not faces:
        return None
    return max(
        faces,
        key=lambda f: float((f.bbox[2] - f.bbox[0]) * (f.bbox[3] - f.bbox[1])),
    )


def faces_any(app: FaceAnalysis, img, sizes=DET_SIZES, thresh: float = 0.5):
    """按多个检测尺寸尝试，返回第一组检出的脸。"""
    for size in sizes:
        app.prepare(ctx_id=-1, det_size=(size, size), det_thresh=thresh)
        faces = list(app.get(img))
        if faces:
            return faces
    return []


def embed(app: FaceAnalysis, path: Path):
    img = load_bgr(path)
    if img is None:
        return None, "unreadable"
    faces = faces_any(app, img)
    face = pick_face(faces)
    if face is None:
        return None, "no_face"
    emb = np.asarray(face.normed_embedding, dtype=np.float32)
    return emb, {
        "det_score": round(float(face.det_score), 4),
        "bbox": [round(float(v), 1) for v in face.bbox],
        "faces": len(faces),
    }


def cosine(a: np.ndarray, b: np.ndarray) -> float:
    return float(np.dot(a, b))


def list_images(directory: Path) -> list[Path]:
    return sorted(
        p for p in directory.iterdir()
        if p.is_file() and p.suffix.lower() in EXTS and not p.name.startswith(".")
    )


def run_matrix(app, directory: Path, out: Path) -> int:
    paths = list_images(directory)
    if not paths:
        print(f"{directory} 下没有图片", file=sys.stderr)
        return 2
    embs, meta = [], []
    for p in paths:
        e, info = embed(app, p)
        embs.append(e)
        meta.append({"path": str(p), "file": p.name, "info": info})
    ids = [i for i, e in enumerate(embs) if e is not None]
    n = len(paths)
    sim = [[None] * n for _ in range(n)]
    for i in ids:
        for j in ids:
            sim[i][j] = round(cosine(embs[i], embs[j]), 4)

    width = max(len(p.name) for p in paths) + 2
    print(" " * width + "".join(f"{j:>7d}" for j in range(n)))
    for i, p in enumerate(paths):
        row = "".join(
            f"{sim[i][j]:7.3f}" if sim[i][j] is not None else "      -"
            for j in range(n)
        )
        print(f"{p.name:<{width}}{row}")

    det = [m for m in meta if m["info"] == "no_face"]
    if det:
        print(f"\n未检出人脸 {len(det)} 张：")
        for m in det:
            print("  " + m["path"])

    off = [
        sim[i][j] for i in ids for j in ids if i < j
    ]
    if off:
        arr = np.array(off)
        print(
            f"\n两两相似度：min={arr.min():.3f} median={np.median(arr):.3f} "
            f"max={arr.max():.3f} n={len(arr)}"
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "mode": "matrix",
        "model": "buffalo_l",
        "directory": str(directory),
        "items": meta,
        "similarity": sim,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n-> {out}")
    return 0


def run_compare(app, ref: Path, images: list[Path], out: Path) -> int:
    ref_emb, ref_info = embed(app, ref)
    if ref_emb is None:
        print(f"参考脸不可用：{ref} {ref_info}", file=sys.stderr)
        return 2
    print(f"ref: {ref.name} {ref_info}")
    results = []
    for p in images:
        emb, info = embed(app, p)
        score = None if emb is None else round(cosine(ref_emb, emb), 4)
        results.append({
            "path": str(p), "file": p.name, "info": info, "similarity": score,
        })
        shown = f"{score:.4f}" if score is not None else "-"
        print(f"{p.name:<60} {shown}  {info if isinstance(info, str) else ''}")
    scored = [r["similarity"] for r in results if r["similarity"] is not None]
    if scored:
        arr = np.array(scored)
        print(
            f"\n相似度：min={arr.min():.3f} median={np.median(arr):.3f} "
            f"max={arr.max():.3f} n={len(arr)}"
        )
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "mode": "compare",
        "model": "buffalo_l",
        "ref": str(ref),
        "ref_info": ref_info,
        "results": results,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"-> {out}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", default="")
    parser.add_argument("--ref", default="")
    parser.add_argument("--images", default="")
    parser.add_argument("--out", required=True)
    parser.add_argument("--det-size", type=int, default=1024)
    args = parser.parse_args()

    app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(args.det_size, args.det_size))

    out = Path(args.out)
    if args.dir:
        return run_matrix(app, Path(args.dir), out)
    if args.ref and args.images:
        images = [Path(x) for x in args.images.split(",") if x.strip()]
        return run_compare(app, Path(args.ref), images, out)
    parser.error("需要 --dir，或 --ref 加 --images")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
