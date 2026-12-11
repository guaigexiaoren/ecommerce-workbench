#!/usr/bin/env python3
"""在成品图上用 inswapper 只换脸（本地、免费，身体/衣服/背景保持像素不变）。

source = 已有成品图；reference = 项目正面脸或同角度脸。
用 .venv-face/bin/python 运行。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

import cv2
from insightface.app import FaceAnalysis
from insightface.model_zoo import get_model

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app.config import load_config  # noqa: E402
from app.face_gen import pick_angle_face  # noqa: E402
from app.oneshot import front_face, task_faces  # noqa: E402
from app.util import atomic_write  # noqa: E402
from face_identity_check import faces_any, load_bgr, pick_face  # noqa: E402
from probe_mask_swap import _metrics  # noqa: E402

DEFAULT_MODEL = Path.home() / ".insightface" / "models" / "inswapper_128.onnx"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--ids", required=True)
    parser.add_argument("--base-dir", required=True)
    parser.add_argument("--name", default="variantB.png")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--index-dir", default="")
    parser.add_argument("--model", default=str(DEFAULT_MODEL))
    parser.add_argument("--face-mode", choices=("auto", "front"), default="front")
    parser.add_argument("--output-name", default="{id}_inswapper.jpg")
    args = parser.parse_args()

    cfg = load_config(args.config)
    ids = [int(x) for x in args.ids.split(",") if x.strip()]
    base_dir = Path(args.base_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    index_dir = Path(args.index_dir) if args.index_dir else cfg.run_dir / "masked_models"
    yaw_by_id: dict[int, float] = {}
    index_path = index_dir / "index.json"
    if index_path.is_file():
        for item in json.loads(index_path.read_text(encoding="utf-8")).get("masked", []):
            yaw_by_id[int(item["id"])] = float(item["pose"][1])

    app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(1024, 1024))
    swapper = get_model(args.model, providers=["CPUExecutionProvider"])

    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = {r["id"]: r for r in conn.execute(
        f"SELECT * FROM tasks WHERE id IN ({','.join('?' * len(ids))})", ids
    )}
    conn.close()

    results = []
    for tid in ids:
        task = rows[tid]
        src_path = base_dir / f"task_{tid}" / args.name
        if not src_path.is_file():
            print(f"{tid}: missing {src_path}")
            continue
        src_img = load_bgr(src_path)
        if src_img is None:
            print(f"{tid}: unreadable {src_path}")
            continue
        src_faces = faces_any(app, src_img)
        src_face = pick_face(src_faces)
        if src_face is None:
            print(f"{tid}: no face in source")
            results.append({"id": tid, "status": "no_face_source"})
            continue

        faces = task_faces(task)
        ref_path = (
            Path(front_face(faces))
            if args.face_mode == "front"
            else Path(pick_angle_face(faces, yaw_by_id.get(tid, 0.0)))
        )
        ref_img = load_bgr(ref_path)
        ref_face = pick_face(faces_any(app, ref_img)) if ref_img is not None else None
        if ref_face is None:
            print(f"{tid}: no face in reference {ref_path}")
            results.append({"id": tid, "status": "no_face_ref"})
            continue

        out_img = swapper.get(src_img, src_face, ref_face, paste_back=True)
        out_path = out_dir / args.output_name.format(id=tid)
        cv2.imwrite(str(out_path), out_img, [int(cv2.IMWRITE_JPEG_QUALITY), 95])

        target = Path(front_face(faces))
        original = Path(task["model_path"])
        metrics = _metrics(app, out_path, target, original)
        item = {
            "id": tid, "status": "done",
            "source": str(src_path), "output": str(out_path),
            "reference": str(ref_path), "metrics": metrics,
        }
        results.append(item)
        print(f"{tid}: sim_target={metrics.get('sim_target')} "
              f"sim_orig={metrics.get('sim_original')} "
              f"pose={metrics.get('pose')} -> {out_path}", flush=True)

    atomic_write(out_dir / "summary.json", json.dumps(
        results, ensure_ascii=False, indent=2).encode())
    print(f"done {len(results)} -> {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
