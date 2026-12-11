#!/usr/bin/env python3
"""方案1-C 探针：糊脸模特 -> 换衣 -> 最后只换脸。

每个任务 2 次图（换衣 + 换脸）+ 2 次 QC，用于验证"衣服阶段不参与身份、脸最后换"。
用 .venv-face/bin/python 运行。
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

SWAP_PROMPT = "pilot/face_swap_face_first_masked.md"


def _retry_known(fn, *args, **kwargs):
    out, call = fn(*args, **kwargs)
    if not out and call.state == "failed_known":
        out, call = fn(*args, **kwargs)
    return out, call


def _one(app, cfg, pcfg, task, task_dir: Path, swap_prompt: str,
         masked_dir: Path, yaw: float) -> dict:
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
    masked = masked_dir / f"task_{tid}.jpg"
    if not masked.is_file():
        return {"id": tid, "status": "mask_missing", "error": str(masked)}

    b_plan = build_variant_plan(
        plan, str(face), "正面", base_path=str(masked), synthetic=False,
        face_first=True,
    )[:6]
    b_prompt = build_face_first_prompt(pcfg, task, b_plan, analysis, face_view="正面")
    if not b_prompt:
        return {"id": tid, "status": "prompt_empty", "error": "build_face_first_prompt 为空"}
    b_prompt += (
        "\n\n# 面部占位\n图2 的面部是占位模糊，不是妆容；必须用图1 的人脸完整重建，"
        "不得保留模糊、马赛克、色块或遮挡。"
    )

    conn = db.connect(pcfg)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        clothes = task_dir / "clothes_on_masked.png"
        clothes, call = _retry_known(
            run_variant_generate, conn, pcfg, task, b_prompt, b_plan, clothes,
            "probe_mask_clothes", preserve_face=False, aspect_path=str(masked),
        )
        if not clothes:
            return {"id": tid, "status": "clothes_failed",
                    "error": f"{call.state} {call.error}"}

        swap_out = task_dir / "clothes_then_swap.jpg"
        swap_out, call = _retry_known(
            _swap, conn, pcfg, task, str(clothes), face, swap_out,
            swap_prompt, "probe_final_swap", face_first=True,
        )
        if not swap_out:
            return {"id": tid, "status": "swap_failed",
                    "error": f"{call.state} {call.error}"}

        fake = dict(task)
        fake["model_path"] = str(clothes)
        swap_qc, qcall = qc_swapped_base(conn, pcfg, fake, swap_out, face)
        if not swap_qc:
            return {"id": tid, "status": "swap_qc_unknown", "error": qcall.error,
                    "output": str(swap_out)}
        atomic_write(task_dir / "final_swap_qc.json", json.dumps(
            swap_qc, ensure_ascii=False, indent=2).encode())

        final_qc, fcall = run_pilot_qc(conn, pcfg, task, swap_out, "probe_final")
        if not final_qc:
            return {"id": tid, "status": "final_qc_unknown", "error": fcall.error,
                    "output": str(swap_out)}
        atomic_write(task_dir / "final_qc.json", json.dumps(
            final_qc, ensure_ascii=False, indent=2).encode())
        metrics = _metrics(app, swap_out, target, Path(task["model_path"]))
        return {
            "id": tid, "status": "done",
            "swap_qc": swap_qc,
            "final_overall": final_qc.get("_overall"),
            "final_items": {k: v.get("verdict") for k, v in
                            (final_qc.get("items") or {}).items()},
            "metrics": metrics,
            "output": str(swap_out),
            "clothes": str(clothes),
            "face_ref": str(face),
        }
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--ids", required=True)
    parser.add_argument("--masked-dir", default="")
    parser.add_argument("--workers", type=int, default=1)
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
    masked_dir = Path(args.masked_dir) if args.masked_dir else cfg.run_dir / "masked_models"
    yaw_by_id: dict[int, float] = {}
    index_path = masked_dir / "index.json"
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
                _one, app, cfg, pcfg, rows[tid],
                out_dir / "artifacts" / f"task_{tid}", swap_prompt, masked_dir,
                yaw_by_id.get(tid, 0.0),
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
                  f"final={item.get('final_overall')} metrics={item.get('metrics')} "
                  f"{item.get('error', '')}", flush=True)

    results.sort(key=lambda x: x["id"])
    atomic_write(out_dir / "summary.json", json.dumps({
        "generated_at": now_iso(), "results": results,
    }, ensure_ascii=False, indent=2).encode())
    print(f"done {len(results)} -> {out_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
