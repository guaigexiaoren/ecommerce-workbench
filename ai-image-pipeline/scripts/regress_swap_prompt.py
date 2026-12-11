#!/usr/bin/env python3
"""回归：用加强换脸提示词重跑原本已通过的 B 任务，确认不会把好的搞坏。"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import api88, db
from app.config import Config, load_config
from app.face_gen import (
    build_variant_plan, clean_pass, failed_items, face_passed,
    qc_swapped_base, run_pilot_qc, run_variant_generate,
)
from app.oneshot import build_one_shot_prompt
from app.prompts import build_chat_body
from app.util import atomic_write, best_aspect_ratio, now_iso

BALANCED_SWAP_PROMPT = (
    "【请务必生成一张符合以下描述的图像】，将【图1】中人物改为【图2】的人物。"
    "必须把图1的脸替换成图2的人脸，不能保留原模特的五官、脸型、肤色。"
    "保持图1的发型、衣服、姿势、背景、光线、构图、画幅不变。"
)
ROUND1 = Path("run/project_12.8/pilot_face_gen/artifacts")
ROUND2 = Path("run/project_12.8/pilot_face_gen_round2/artifacts")
FRONT10 = Path("run/project_12.8/pilot_front_only_10/artifacts")
FRONT3 = Path("run/project_12.8/pilot_front_only/artifacts")


def _prod(cfg: Config) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _pilot(cfg: Config) -> sqlite3.Connection:
    conn = db.connect(cfg)
    conn.execute("PRAGMA foreign_keys=OFF")
    return conn


def _find(tid: int, name: str) -> Path | None:
    for root in (ROUND2, ROUND1, FRONT10, FRONT3):
        path = root / f"task_{tid}" / name
        if path.is_file():
            return path
    return None


def _blocked_unknown(cfg: Config, tid: int, stage: str) -> bool:
    conn = _pilot(cfg)
    try:
        return conn.execute(
            "SELECT 1 FROM api_calls WHERE task_id=? AND stage=? AND state='unknown' LIMIT 1",
            (tid, stage),
        ).fetchone() is not None
    finally:
        conn.close()


def _swap(conn, cfg: Config, task, synth: Path, out: Path):
    body = build_chat_body(
        cfg, cfg.image_model, BALANCED_SWAP_PROMPT, [task["model_path"], str(synth)],
        image_resolution=cfg.image_resolution,
        aspect_ratio=best_aspect_ratio(task["model_path"]),
    )
    result = api88.paid_chat(
        conn, cfg, task_id=task["id"], stage="regress_swap_balanced", attempt=0,
        model=cfg.image_model, body=body, expect="image",
    )
    if result.state != "succeeded" or not result.image:
        return None, result
    atomic_write(out, result.image)
    return out, result


def process(cfg: Config, pcfg: Config, tid: int, out_dir: Path) -> dict:
    result = {"id": tid, "status": "error", "error": ""}
    prod = _prod(cfg)
    conn = _pilot(pcfg)
    try:
        task = prod.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not task:
            result["error"] = "任务不存在"
            return result
        desc_path = _find(tid, "describe.json")
        synth = _find(tid, "synthetic_face_front.png")
        if not desc_path or not synth:
            result["error"] = "缺少 describe 或 front synth"
            return result
        desc = json.loads(desc_path.read_text(encoding="utf-8"))
        prompts = json.loads(task["prompt_json"] or "{}")
        plan = prompts.get("reference_plan") or []
        task_dir = out_dir / "artifacts" / f"task_{tid}"
        task_dir.mkdir(parents=True, exist_ok=True)

        if _blocked_unknown(pcfg, tid, "regress_swap_balanced") \
                or _blocked_unknown(pcfg, tid, "pilot_face_swap_qc"):
            result.update(status="unknown_billing", error="换脸/质检 unknown")
            return result
        swapped = task_dir / "swapped_balanced.png"
        swapped, call = _swap(conn, pcfg, task, synth, swapped)
        if not swapped and call.state == "failed_known":
            swapped, call = _swap(conn, pcfg, task, synth, swapped)
        if not swapped:
            result.update(status="swap_failed", error=f"{call.state} {call.error}")
            return result
        swap_qc, call = qc_swapped_base(conn, pcfg, task, swapped, synth)
        atomic_write(task_dir / "swap_qc.json",
                     json.dumps(swap_qc or {"error": call.error}, ensure_ascii=False, indent=2).encode())
        result["swap"] = {
            "face_is_target": (swap_qc or {}).get("face_is_target"),
            "clothes_preserved": (swap_qc or {}).get("clothes_preserved"),
            "pose_preserved": (swap_qc or {}).get("pose_preserved"),
            "background_preserved": (swap_qc or {}).get("background_lighting_preserved"),
            "overall": (swap_qc or {}).get("overall"),
            "reason": (swap_qc or {}).get("reason"),
        }
        if (swap_qc or {}).get("face_is_target") != "pass":
            result.update(status="swap_face_bad", error="加强提示词换脸失败")
            return result

        b_plan = build_variant_plan(
            plan, str(synth), desc.get("head_angle", ""), base_path=str(swapped),
        )
        b_prompt = build_one_shot_prompt(
            task, b_plan,
            {"garment_keywords": prompts.get("garment_keywords") or {},
             "length_hint": prompts.get("length_hint") or {}},
            face_view=desc.get("head_angle", ""),
        ) or prompts.get("one_shot_prompt", "")
        b_path = task_dir / "variantB.png"
        if _blocked_unknown(pcfg, tid, "regress_b") \
                or _blocked_unknown(pcfg, tid, "pilot_qc_regress_b"):
            result.update(status="B_failed", error="B unknown")
            return result
        b_path, call = run_variant_generate(
            conn, pcfg, task, b_prompt, b_plan, b_path,
            stage="regress_b", preserve_face=True,
        )
        if not b_path and call.state == "failed_known":
            b_path, call = run_variant_generate(
                conn, pcfg, task, b_prompt, b_plan, b_path,
                stage="regress_b", attempt=1, preserve_face=True,
            )
        if not b_path:
            result.update(status="B_failed", error=f"{call.state} {call.error}")
            return result
        b_qc, call = run_pilot_qc(conn, pcfg, task, b_path, "regress_b")
        atomic_write(task_dir / "variantB_qc.json",
                     json.dumps(b_qc or {"error": call.error}, ensure_ascii=False, indent=2).encode())
        result["B"] = {
            "face_pass": face_passed(b_qc),
            "clean": clean_pass(b_qc),
            "failed": failed_items(b_qc),
            "overall": (b_qc or {}).get("_overall"),
        }
        result["status"] = "B_done"
        return result
    except Exception as exc:  # noqa: BLE001
        result.update(status="error", error=str(exc))
        return result
    finally:
        conn.close()
        prod.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--ids", default="13,70,6,7,31,37")
    parser.add_argument("--workers", type=int, default=5)
    parser.add_argument("--out-dir", default="run/project_12.8/pilot_front_only_swapregress")
    args = parser.parse_args()

    cfg = load_config(args.config)
    out_dir = Path(args.out_dir)
    pcfg = replace(
        cfg,
        db_path=out_dir / "pilot.db",
        artifacts_dir=out_dir / "artifacts",
        cache_dir=out_dir / "cache",
        logs_dir=out_dir / "logs",
        daily_paid_call_limit=0,
    )
    pcfg.ensure_dirs()
    db.init_db(pcfg)
    ids = [int(x) for x in args.ids.split(",") if x.strip()]
    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(process, cfg, pcfg, tid, out_dir): tid for tid in ids}
        for future in as_completed(futures):
            tid = futures[future]
            try:
                item = future.result()
            except Exception as exc:  # noqa: BLE001
                item = {"id": tid, "status": "error", "error": str(exc)}
            results.append(item)
            print(f"task {tid}: {item.get('status')} swap={item.get('swap')} B={item.get('B')} {item.get('error','')}")
    results.sort(key=lambda x: x.get("id", 0))
    summary = {"generated_at": now_iso(), "ids": ids, "results": results}
    atomic_write(out_dir / "summary.json",
                 json.dumps(summary, ensure_ascii=False, indent=2).encode())
    print(f"done {len(results)} -> {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
