#!/usr/bin/env python3
"""对指定任务用“糊脸模特底图”重新生成 B-2，供 finalize 做正面 inswapper。

只生成衣服图，不换脸、不做 QC；每任务 1 次图片调用。
用 .venv-face/bin/python 运行。
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np
from insightface.app import FaceAnalysis

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app import db  # noqa: E402
from app.config import load_config  # noqa: E402
from app.face_gen import build_variant_plan, run_variant_generate  # noqa: E402
from app.oneshot import build_face_first_prompt, front_face, task_faces  # noqa: E402
from app.util import atomic_write, now_iso  # noqa: E402
from face_identity_check import faces_any, load_bgr, pick_face  # noqa: E402
from mask_model_face import mask_one  # noqa: E402

PLACEHOLDER = (
    "\n\n# 面部占位\n图2 的面部是占位模糊，不是妆容；必须用图1 的人脸完整重建，"
    "不得保留模糊、马赛克、色块或遮挡。"
)


def one(tid: int, cfg, pcfg, out_dir: Path, blur_factor: float) -> dict:
    conn = db.connect(cfg)
    paid = db.connect(pcfg)
    paid.execute("PRAGMA foreign_keys=OFF")
    try:
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not task:
            return {"id": tid, "status": "not_found"}
        prompts = json.loads(task["prompt_json"] or "{}")
        plan = prompts.get("reference_plan") or []
        analysis = {
            "garment_keywords": prompts.get("garment_keywords") or {},
            "length_hint": prompts.get("length_hint") or {},
        }
        face = front_face(task_faces(task))
        img = load_bgr(Path(task["model_path"]))
        if img is None:
            return {"id": tid, "status": "unreadable_model"}
        model_face = pick_face(faces_any(app, img))
        if model_face is None:
            return {"id": tid, "status": "no_model_face"}
        masked = out_dir / "masked" / f"task_{tid}.jpg"
        masked.parent.mkdir(parents=True, exist_ok=True)
        cv2.imwrite(
            str(masked),
            mask_one(img, model_face, 1.35, 9.0, blur_factor),
            [int(cv2.IMWRITE_JPEG_QUALITY), 95],
        )
        b_plan = build_variant_plan(
            plan, face, "正面", base_path=str(masked),
            synthetic=False, face_first=True,
        )[:6]
        prompt = build_face_first_prompt(pcfg, task, b_plan, analysis, face_view="正面")
        if not prompt:
            return {"id": tid, "status": "prompt_empty"}
        prompt += PLACEHOLDER
        gen = out_dir / "artifacts" / f"task_{tid}" / "variantB.png"
        gen.parent.mkdir(parents=True, exist_ok=True)
        path, call = run_variant_generate(
            paid, pcfg, task, prompt, b_plan, gen, "masked_rerun",
            preserve_face=False, aspect_path=str(masked),
        )
        if not path:
            return {"id": tid, "status": "failed", "error": f"{call.state}: {call.error}"}
        return {"id": tid, "status": "generated", "output": str(path)}
    finally:
        conn.close(); paid.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--ids", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--blur-factor", type=float, default=0.85)
    parser.add_argument("--workers", type=int, default=3)
    args = parser.parse_args()

    global app
    cfg = load_config(args.config)
    out_dir = Path(args.out_dir)
    pcfg = replace(
        cfg,
        db_path=out_dir / "pilot.db",
        artifacts_dir=out_dir / "artifacts",
        cache_dir=out_dir / "cache",
        logs_dir=out_dir / "logs",
    )
    pcfg.ensure_dirs()
    db.init_db(pcfg)
    app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(1024, 1024))
    ids = [int(x) for x in args.ids.split(",") if x.strip()]

    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(one, tid, cfg, pcfg, out_dir, args.blur_factor): tid
            for tid in ids
        }
        for future in as_completed(futures):
            item = future.result()
            results.append(item)
            print(item, flush=True)
    results.sort(key=lambda x: x["id"])
    atomic_write(out_dir / "summary.json", json.dumps({
        "generated_at": now_iso(), "blur_factor": args.blur_factor,
        "results": results,
    }, ensure_ascii=False, indent=2).encode())
    ok = sum(1 for x in results if x["status"] == "generated")
    print(f"done {ok}/{len(results)} -> {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
