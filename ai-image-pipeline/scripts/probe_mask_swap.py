#!/usr/bin/env python3
"""方案1 探针：把模特图的脸糊掉，再做只换脸，测身份相似度与糊脸残留。

每个任务 1 次换脸 + 1 次换脸 QC（走 paid_chat 台账），不做衣服重绘。
用 .venv-face/bin/python 运行（需要 insightface / opencv）。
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
from app.face_gen import qc_swapped_base  # noqa: E402
from app.oneshot import front_face, task_faces  # noqa: E402
from app.prompts import read_prompt_file  # noqa: E402
from app.util import atomic_write, now_iso  # noqa: E402
from face_identity_check import cosine, embed, faces_any, load_bgr, pick_face  # noqa: E402
from mask_model_face import mask_one  # noqa: E402
from run_front_only_batch import _prod, _swap  # noqa: E402

MASKED_PROMPT = "pilot/face_swap_face_first_masked.md"


def _largest_face(app: FaceAnalysis, path: Path):
    img = load_bgr(path)
    if img is None:
        return None, None
    face = pick_face(faces_any(app, img))
    return face, img


def _sharpness(img: np.ndarray, face) -> float:
    x1, y1, x2, y2 = [int(v) for v in face.bbox]
    h, w = img.shape[:2]
    x1, y1 = max(0, x1), max(0, y1)
    x2, y2 = min(w, x2), min(h, y2)
    if x2 - x1 < 8 or y2 - y1 < 8:
        return 0.0
    crop = cv2.cvtColor(img[y1:y2, x1:x2], cv2.COLOR_BGR2GRAY)
    return float(cv2.Laplacian(crop, cv2.CV_64F).var())


def _metrics(app: FaceAnalysis, out_path: Path, target: Path, original: Path) -> dict:
    face, img = _largest_face(app, out_path)
    if face is None:
        return {"detected": False}
    out_emb = np.asarray(face.normed_embedding, dtype=np.float32)
    t_emb, _ = embed(app, target)
    o_emb, _ = embed(app, original)
    return {
        "detected": True,
        "sim_target": round(cosine(out_emb, t_emb), 4) if t_emb is not None else None,
        "sim_original": round(cosine(out_emb, o_emb), 4) if o_emb is not None else None,
        "sharpness": round(_sharpness(img, face), 2),
        "det_score": round(float(face.det_score), 4),
        "pose": [round(float(v), 1) for v in face.pose] if getattr(face, "pose", None) is not None else None,
    }


def _one(app, cfg, pcfg, task, task_dir: Path, prompt: str) -> dict:
    tid = task["id"]
    task_dir.mkdir(parents=True, exist_ok=True)
    target = Path(front_face(task_faces(task)))
    original = Path(task["model_path"])

    face, img = _largest_face(app, original)
    if face is None:
        return {"id": tid, "status": "no_face", "error": "模特图没检出人脸"}
    masked_path = task_dir / "model_masked.jpg"
    masked = mask_one(img, face, expand=1.35, feather=9.0)
    cv2.imwrite(str(masked_path), masked, [int(cv2.IMWRITE_JPEG_QUALITY), 95])
    atomic_write(task_dir / "mask_meta.json", json.dumps({
        "bbox": [round(float(v), 1) for v in face.bbox],
        "pose": [round(float(v), 1) for v in face.pose],
        "det_score": round(float(face.det_score), 4),
        "src": str(original),
    }, ensure_ascii=False, indent=2).encode())

    conn = db.connect(pcfg)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        out = task_dir / "masked_swap.jpg"
        out_path, call = _swap(
            conn, pcfg, task, str(masked_path), target, out, prompt,
            "probe_mask_swap", face_first=True,
        )
        if not out_path and call.state == "failed_known":
            out_path, call = _swap(
                conn, pcfg, task, str(masked_path), target, out, prompt,
                "probe_mask_swap", face_first=True,
            )
        if not out_path:
            return {"id": tid, "status": "failed", "error": f"{call.state} {call.error}"}
        qc, qcall = qc_swapped_base(conn, pcfg, task, out_path, target)
        if not qc:
            return {"id": tid, "status": "qc_unknown", "error": qcall.error,
                    "output": str(out_path)}
        atomic_write(task_dir / "masked_swap_qc.json", json.dumps(
            qc, ensure_ascii=False, indent=2).encode())
        metrics = _metrics(app, out_path, target, original)
        ok = (
            qc.get("face_is_target") == "pass"
            and qc.get("overall") == "pass"
            and metrics.get("detected")
            and (metrics.get("sharpness") or 0) >= 30
        )
        return {
            "id": tid, "status": "pass" if ok else "manual",
            "face_is_target": qc.get("face_is_target"),
            "overall": qc.get("overall"),
            "metrics": metrics,
            "output": str(out_path),
            "masked": str(masked_path),
            "pose": [round(float(v), 1) for v in face.pose],
        }
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--ids", required=True)
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()

    cfg = load_config(args.config)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    pcfg = replace(
        cfg,
        db_path=out_dir / "pilot.db",
        artifacts_dir=out_dir / "artifacts",
        cache_dir=out_dir / "cache",
        logs_dir=out_dir / "logs",
        daily_paid_call_limit=cfg.daily_paid_call_limit or 200,
    )
    pcfg.ensure_dirs()
    db.init_db(pcfg)
    prompt = read_prompt_file(pcfg, MASKED_PROMPT)
    print(f"prompt={MASKED_PROMPT} chars={len(prompt)}", flush=True)

    app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(1024, 1024))

    prod = _prod(cfg)
    ids = [int(x) for x in args.ids.split(",") if x.strip()]
    rows = {r["id"]: r for r in prod.execute(
        f"SELECT * FROM tasks WHERE id IN ({','.join('?' * len(ids))})", ids
    )}
    prod.close()

    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {
            pool.submit(
                _one, app, cfg, pcfg, rows[tid],
                out_dir / "artifacts" / f"task_{tid}", prompt,
            ): tid
            for tid in ids if tid in rows
        }
        for fut in as_completed(futs):
            tid = futs[fut]
            try:
                item = fut.result()
            except Exception as exc:  # noqa: BLE001
                item = {"id": tid, "status": "error", "error": str(exc)}
            results.append(item)
            print(f"task {tid}: {item.get('status')} {item.get('metrics', '')} "
                  f"{item.get('error', '')}", flush=True)

    results.sort(key=lambda x: x["id"])
    atomic_write(out_dir / "summary.json", json.dumps({
        "generated_at": now_iso(), "results": results,
    }, ensure_ascii=False, indent=2).encode())
    print(f"done pass={sum(1 for x in results if x['status']=='pass')}"
          f"/{len(results)} -> {out_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
