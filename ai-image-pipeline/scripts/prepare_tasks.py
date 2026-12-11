#!/usr/bin/env python3
"""为正面人脸流程准备 tasks.prompt_json。

- 只用项目正面人脸；忽略 VLM 的 best_face_index / angle path。
- 选脸只用于判断模特脸是否可见/可换；不可见/不可换 -> skip_face。
- 服装分析走现有 generate_prompts。
- 写完把任务置 NEEDS_REVIEW，普通 worker 不会抢跑；批次引擎按 --ids 处理。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db
from app.config import load_config
from app.faces import keep_glasses_no_swap, select_generation_face
from app.models import NEEDS_REVIEW, PENDING
from app.oneshot import front_face, task_faces
from app.prompts import generate_prompts
from app.util import atomic_write, now_iso


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _has_plan(task) -> bool:
    try:
        data = json.loads(task["prompt_json"] or "{}")
    except (TypeError, ValueError):
        return False
    return bool(data.get("reference_plan"))


def _unknown_stages(conn, tid: int) -> set[str]:
    rows = conn.execute(
        "SELECT DISTINCT u.stage FROM api_calls u "
        "WHERE u.task_id=? AND u.state='unknown' "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM api_calls s WHERE s.task_id=u.task_id "
        "  AND s.stage=u.stage AND s.state='succeeded'"
        ")",
        (tid,),
    ).fetchall()
    return {r["stage"] for r in rows}


def prepare_one(
    cfg, tid: int, dry_run: bool = False, force: bool = False,
    ignore_swappable: bool = False,
) -> dict:
    result = {"id": tid, "status": "error", "error": ""}
    conn = db.connect(cfg)
    try:
        task = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not task:
            result["error"] = "任务不存在"
            return result
        if task["status"] == "DONE":
            result["status"] = "skip_done"
            return result
        if _has_plan(task) and not force:
            result["status"] = "skip_prepared"
            return result

        faces = task_faces(task)
        front = front_face(faces)
        if not front:
            result.update(status="failed", error="没有正面人脸")
            return result
        if not Path(front).is_file():
            result.update(status="failed", error=f"正面人脸不存在: {front}")
            return result
        result["front"] = front
        if dry_run:
            result.update(status="dry_run", generation_face=front, skip_face=False)
            return result

        unknown = _unknown_stages(conn, tid)
        result["prior_unknown"] = sorted(unknown)

        sel = {
            "visible": True, "swappable": True, "path": front, "view": "正面",
            "confidence": "", "reason": "prior unknown，直接用正面", "result": None,
            "warning": "",
        }
        if "face_select" not in unknown:
            fake = dict(task)
            fake["face_paths"] = json.dumps([front], ensure_ascii=False)
            sel = select_generation_face(conn, cfg, fake)
            result["face_select_state"] = (
                sel["result"].state if sel.get("result") else "not_called"
            )
        else:
            result["face_select_state"] = "prior_unknown"

        skip_face = not sel.get("visible")
        if keep_glasses_no_swap(sel):
            skip_face = True
        if not ignore_swappable and not sel.get("swappable", True):
            skip_face = True
        result["skip_face"] = bool(skip_face)
        result["face_select_reason"] = sel.get("reason", "")

        if dry_run:
            result["status"] = "dry_run"
            result["generation_face"] = "" if skip_face else front
            return result

        if "prompt" in unknown:
            result.update(status="failed", error="服装分析 prior unknown，不重发")
            conn.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE id=?",
                (NEEDS_REVIEW, now_iso(), tid),
            )
            conn.commit()
            return result

        payload, call = generate_prompts(
            conn, cfg, task,
            generation_face=None if skip_face else front,
            face_view=None if skip_face else "正面",
            skip_face=skip_face,
        )
        if call is not None and call.state == "failed_known":
            payload, call = generate_prompts(
                conn, cfg, task,
                generation_face=None if skip_face else front,
                face_view=None if skip_face else "正面",
                skip_face=skip_face,
            )
        if call is not None and call.state == "unknown":
            result.update(status="failed", error="服装分析 unknown，不重发")
            conn.execute(
                "UPDATE tasks SET status=?, updated_at=? WHERE id=?",
                (NEEDS_REVIEW, now_iso(), tid),
            )
            conn.commit()
            return result

        payload.update({
            "face_policy": "front_only",
            "generation_face": "" if skip_face else front,
            "face_view": "" if skip_face else "正面",
            "face_visible": not skip_face,
            "skip_face": bool(skip_face),
            "face_select_reason": sel.get("reason", ""),
            "face_select_confidence": sel.get("confidence", ""),
            "face_select_warning": sel.get("warning", ""),
            "face_select_state": result.get("face_select_state", "not_called"),
        })
        conn.execute(
            "UPDATE tasks SET prompt_json=?, garment_keywords=?, length_hint=?, "
            "status=?, updated_at=? WHERE id=?",
            (
                json.dumps(payload, ensure_ascii=False),
                json.dumps(payload.get("garment_keywords", {}), ensure_ascii=False),
                json.dumps(payload.get("length_hint", {}), ensure_ascii=False),
                NEEDS_REVIEW, now_iso(), tid,
            ),
        )
        conn.commit()
        result.update(
            status="prepared",
            generation_face=payload["generation_face"],
            reference_count=len(payload.get("reference_plan") or []),
        )
        return result
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="准备正面人脸流程的 prompt_json")
    parser.add_argument("--config", required=True)
    parser.add_argument("--all-pending", action="store_true")
    parser.add_argument("--ids", default="")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--force", action="store_true")
    parser.add_argument(
        "--ignore-swappable", action="store_true",
        help="不因 face_swappable=false 跳过；但墨镜/眼睛不可见仍保留原脸不换",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    cfg = load_config(args.config)
    conn = db.connect(cfg)
    try:
        if args.ids.strip():
            ids = [int(x) for x in args.ids.split(",") if x.strip()]
        else:
            rows = conn.execute(
                "SELECT id FROM tasks WHERE status=? ORDER BY id", (PENDING,)
            ).fetchall()
            ids = [r["id"] for r in rows]
    finally:
        conn.close()
    if args.limit > 0:
        ids = ids[: args.limit]
    if not ids:
        print("没有待准备任务")
        return 0

    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(
                prepare_one, cfg, tid, args.dry_run, args.force, args.ignore_swappable,
            ): tid
            for tid in ids
        }
        for future in as_completed(futures):
            tid = futures[future]
            try:
                item = future.result()
            except Exception as exc:  # noqa: BLE001
                item = {"id": tid, "status": "error", "error": str(exc)}
            results.append(item)
            print(
                f"task {tid}: {item.get('status')} skip_face={item.get('skip_face')} "
                f"face={item.get('generation_face') or item.get('front') or ''} "
                f"{item.get('error', '')}",
                flush=True,
            )
    results.sort(key=lambda x: x.get("id", 0))
    out = Path(args.out) if args.out else Path(cfg.run_dir) / "prepare_summary.json"
    summary = {
        "generated_at": now_iso(),
        "dry_run": args.dry_run,
        "ids": ids,
        "prepared": sum(1 for x in results if x.get("status") == "prepared"),
        "skip_face": [x["id"] for x in results if x.get("skip_face")],
        "unknown": [
            {"id": x["id"], "stages": x.get("prior_unknown") or []}
            for x in results
            if x.get("prior_unknown")
        ],
        "results": results,
    }
    atomic_write(out, json.dumps(summary, ensure_ascii=False, indent=2).encode())
    print(f"done prepared={summary['prepared']} skip_face={summary['skip_face']} -> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
