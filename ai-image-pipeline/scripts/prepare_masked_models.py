#!/usr/bin/env python3
"""预生成"糊脸模特图"，供方案1 的换脸流程使用（本地、免费）。

输出到 <run_dir>/masked_models/task_<id>.jpg + index.json。
检测不到人脸的任务会列出来，可用 --manual-box-file 手动补框。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import cv2
from insightface.app import FaceAnalysis

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app.config import load_config  # noqa: E402
from face_identity_check import load_bgr, pick_face  # noqa: E402
from mask_model_face import mask_one  # noqa: E402


def task_rows(db_path: Path, ids: list[int] | None):
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if ids:
            marks = ",".join("?" * len(ids))
            return conn.execute(
                f"SELECT id, sku, model_path FROM tasks WHERE id IN ({marks})",
                ids,
            ).fetchall()
        return conn.execute(
            "SELECT id, sku, model_path FROM tasks "
            "WHERE model_path IS NOT NULL AND model_path != ''"
        ).fetchall()
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--ids", default="", help="逗号分隔；空=全部有模特图的任务")
    parser.add_argument("--out", default="", help="默认 <run_dir>/masked_models")
    parser.add_argument("--det-size", type=int, default=1024)
    parser.add_argument("--expand", type=float, default=1.35)
    parser.add_argument("--feather", type=float, default=9.0)
    parser.add_argument("--mode", choices=("blur", "pixel"), default="blur")
    args = parser.parse_args()

    cfg = load_config(args.config)
    ids = [int(x) for x in args.ids.split(",") if x.strip()] or None
    rows = task_rows(cfg.db_path, ids)
    out_dir = Path(args.out) if args.out else cfg.run_dir / "masked_models"
    out_dir.mkdir(parents=True, exist_ok=True)

    app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(args.det_size, args.det_size))

    index = []
    missed = []
    for row in rows:
        tid = int(row["id"])
        src = Path(str(row["model_path"]))
        img = load_bgr(src)
        if img is None:
            missed.append({"id": tid, "sku": row["sku"], "path": str(src),
                           "reason": "unreadable"})
            continue
        face = pick_face(list(app.get(img)))
        if face is None:
            missed.append({"id": tid, "sku": row["sku"], "path": str(src),
                           "reason": "no_face"})
            continue
        masked = mask_one(img, face, expand=args.expand, feather=args.feather)
        dst = out_dir / f"task_{tid}.jpg"
        cv2.imwrite(str(dst), masked, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
        index.append({
            "id": tid, "sku": row["sku"], "src": str(src), "out": str(dst),
            "bbox": [round(float(v), 1) for v in face.bbox],
            "pose": [round(float(v), 1) for v in face.pose],
            "det_score": round(float(face.det_score), 4),
        })
        print(f"{tid:>4} {row['sku']:<16} yaw={face.pose[1]:>6.1f} "
              f"pitch={face.pose[0]:>5.1f} det={face.det_score:.3f} -> {dst.name}",
              flush=True)

    (out_dir / "index.json").write_text(json.dumps({
        "masked": index, "missed": missed,
        "mode": args.mode, "expand": args.expand,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nmasked={len(index)} missed={len(missed)} -> {out_dir}")
    if missed:
        print("未检出：")
        for m in missed:
            print(f"  {m['id']} {m['sku']} {m['reason']} {m['path']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
