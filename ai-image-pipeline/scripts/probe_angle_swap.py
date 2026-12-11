#!/usr/bin/env python3
"""1E 探针：标准 B 流程，但换脸用同角度人脸（不做糊脸、不改流程）。

B-1: [同角度人脸, 模特原图] -> 换脸
B-2: [同角度人脸, 换脸底图, 服装] -> 换衣
每任务 2 次图 + 2 次 QC。
"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path

from insightface.app import FaceAnalysis

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app import db  # noqa: E402
from app.config import load_config  # noqa: E402
from app.face_gen import (  # noqa: E402
    build_variant_plan, pick_angle_face, qc_swapped_base, run_pilot_qc,
    run_variant_generate,
)
from app.oneshot import build_face_first_prompt, front_face, task_faces  # noqa: E402
from app.prompts import read_prompt_file  # noqa: E402
from app.util import atomic_write, now_iso  # noqa: E402
from probe_mask_swap import _metrics  # noqa: E402
from run_front_only_batch import _prod, _swap  # noqa: E402

SWAP_PROMPT = "pilot/face_swap_face_first.md"


def _retry_known(fn, *args, **kwargs):
    out, call = fn(*args, **kwargs)
    if not out and call.state == "failed_known":
        out, call = fn(*args, **kwargs)
    return out, call


def _one(app, pcfg, task, task_dir: Path, swap_prompt: str, yaw: float,
         swap_only: bool = False) -> dict:
    tid = task["id"]
    task_dir.mkdir(parents=True, exist_ok=True)
    prompts = json.loads(task["prompt_json"] or "{}")
    plan = prompts.get("reference_plan") or []
    analysis = {
        "garment_keywords": prompts.get("garment_keywords") or {},
        "length_hint": prompts.get("length_hint") or {},
    }
    face = Path(pick_angle_face(task_faces(task), yaw))
    target = Path(front_face(task_faces(task)))
    original = Path(task["model_path"])

    conn = db.connect(pcfg)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        swapped = task_dir / "angle_swap.jpg"
        swapped, call = _retry_known(
            _swap, conn, pcfg, task, str(original), face, swapped,
            swap_prompt, "probe_angle_swap", face_first=True,
        )
        if not swapped:
            return {"id": tid, "status": "swap_failed",
                    "error": f"{call.state} {call.error}"}
        swap_qc, qcall = qc_swapped_base(conn, pcfg, task, swapped, face)
        atomic_write(task_dir / "angle_swap_qc.json", json.dumps(
            swap_qc or {"error": qcall.error}, ensure_ascii=False, indent=2).encode())
        swap_metrics = _metrics(app, swapped, target, original)
        if swap_only:
            return {
                "id": tid, "status": "done", "swap_only": True,
                "face_ref": str(face), "swap_qc": swap_qc,
                "swap_metrics": swap_metrics, "swap_output": str(swapped),
            }

        b_plan = build_variant_plan(
            plan, str(face), "正面", base_path=str(swapped), synthetic=False,
            face_first=True,
        )[:6]
        b_prompt = build_face_first_prompt(pcfg, task, b_plan, analysis, face_view="正面")
        if not b_prompt:
            return {"id": tid, "status": "prompt_empty"}
        b_out = task_dir / "angle_clothes.png"
        b_path, call = _retry_known(
            run_variant_generate, conn, pcfg, task, b_prompt, b_plan, b_out,
            "probe_angle_b", preserve_face=True, aspect_path=str(swapped),
        )
        if not b_path:
            return {"id": tid, "status": "clothes_failed",
                    "error": f"{call.state} {call.error}"}
        b_qc, bcall = run_pilot_qc(conn, pcfg, task, b_path, "probe_angle_b")
        atomic_write(task_dir / "angle_clothes_qc.json", json.dumps(
            b_qc or {"error": bcall.error}, ensure_ascii=False, indent=2).encode())

        return {
            "id": tid, "status": "done",
            "face_ref": str(face),
            "swap_qc": swap_qc,
            "swap_metrics": swap_metrics,
            "b_overall": (b_qc or {}).get("_overall"),
            "b_items": {k: v.get("verdict") for k, v in
                        ((b_qc or {}).get("items") or {}).items()},
            "b_metrics": _metrics(app, b_path, target, original),
            "swap_output": str(swapped),
            "clothes_output": str(b_path),
        }
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--ids", required=True)
    parser.add_argument("--index-dir", default="")
    parser.add_argument("--workers", type=int, default=1)
    parser.add_argument("--swap-only", action="store_true")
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
    swap_prompt = read_prompt_file(pcfg, SWAP_PROMPT)
    index_dir = Path(args.index_dir) if args.index_dir else cfg.run_dir / "masked_models"
    yaw_by_id: dict[int, float] = {}
    index_path = index_dir / "index.json"
    if index_path.is_file():
        for item in json.loads(index_path.read_text(encoding="utf-8")).get("masked", []):
            yaw_by_id[int(item["id"])] = float(item["pose"][1])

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
                _one, app, pcfg, rows[tid],
                out_dir / "artifacts" / f"task_{tid}", swap_prompt,
                yaw_by_id.get(tid, 0.0), args.swap_only,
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
            print(f"task {tid}: {item.get('status')} "
                  f"swap={item.get('swap_metrics')} b={item.get('b_metrics')} "
                  f"{item.get('error', '')}", flush=True)

    results.sort(key=lambda x: x["id"])
    atomic_write(out_dir / "summary.json", json.dumps({
        "generated_at": now_iso(), "results": results,
    }, ensure_ascii=False, indent=2).encode())
    print(f"done {len(results)} -> {out_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
