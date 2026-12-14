"""把 finalize_with_inswapper 的结果写回任务，并落到货号 AI成品。

新目录（项目/日期/货号）下：
- QC 干净 -> AI成品/成功对比图/<模特名>_AI + _对比
- manual / qc_unknown / skip_face -> AI成品/人工审核/
- 戴墨镜的换脸结果 -> AI成品/人工审核/（即使 QC 通过也人工复核）
任务状态保持 NEEDS_REVIEW，等人工审核；不自动进确认图。
"""
from __future__ import annotations

import json
from pathlib import Path

from . import db
from .config import Config
from .deliver import deliver_task
from .face_gen import clean_pass
from .models import (
    ABANDONED, DONE, NEEDS_REVIEW, UNKNOWN_BILLING,
    can_transition, transition,
)
from .util import now_iso


def _load_summary(run_dir: Path) -> list[dict]:
    path = run_dir / "summary.json"
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            results = data.get("results") or data.get("entries") or []
            if results:
                return results
        except (OSError, ValueError):
            pass
    # 没有 summary 时，从 task_<id>/final.* 兜底
    out = []
    for task_dir in sorted(run_dir.glob("task_*")):
        try:
            tid = int(task_dir.name.split("_", 1)[1])
        except (IndexError, ValueError):
            continue
        final = next(
            (p for p in (task_dir / "final.jpg", task_dir / "final.png",
                         task_dir / "final.jpeg") if p.is_file()),
            None,
        )
        if not final:
            continue
        qc_path = task_dir / "final_qc.json"
        qc = None
        if qc_path.is_file():
            try:
                qc = json.loads(qc_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                qc = None
        out.append({"id": tid, "final": str(final), "qc": qc,
                    "status": "pass" if clean_pass(qc) else "manual"})
    return out


def _decision(result: dict) -> tuple[str, dict, str | None]:
    """返回 (qc_overall, qc, last_error)。"""
    status = str(result.get("status") or "")
    qc = result.get("qc") or {}
    error = result.get("error") or None
    if status == "skip_face":
        return "uncertain", {"skip_face": True, "overall": "uncertain"}, None
    if status == "qc_unknown" or not qc:
        return "uncertain", qc or {}, error or "finalize QC 未完成"
    if status == "pass" and clean_pass(qc):
        return "pass", qc, None
    return "manual", qc, error


def publish_finalized(cfg: Config, run_dir: str | Path, ids: set[int] | None = None,
                      dry_run: bool = False) -> dict:
    run_dir = Path(run_dir)
    results = _load_summary(run_dir)
    summary = {"total": len(results), "delivered": 0, "missing": 0,
               "skipped": 0, "failed": 0, "dry_run": dry_run}
    if not results:
        return summary

    conn = db.connect(cfg)
    try:
        for result in results:
            try:
                tid = int(result.get("id"))
            except (TypeError, ValueError):
                summary["skipped"] += 1
                continue
            if ids is not None and tid not in ids:
                summary["skipped"] += 1
                continue
            final = Path(str(result.get("final") or result.get("output") or ""))
            if not final.is_file():
                summary["missing"] += 1
                continue
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            if not task:
                summary["missing"] += 1
                continue
            if task["status"] in (DONE, ABANDONED, UNKNOWN_BILLING):
                summary["skipped"] += 1
                continue

            overall, qc, error = _decision(result)
            try:
                prompts = json.loads(task["prompt_json"] or "{}")
            except (TypeError, ValueError):
                prompts = {}
            if prompts.get("glasses") == "sunglasses":
                overall = "manual"
                qc = dict(qc) if isinstance(qc, dict) else {}
                qc["sunglasses_manual"] = True
            target = "成功对比图" if overall == "pass" else "人工审核"
            if dry_run:
                print(f"task {tid}: {target} <- {final.name} ({overall})")
                summary["delivered"] += 1
                continue

            fields = {
                "final_path": str(final),
                "qc_json": json.dumps(qc, ensure_ascii=False),
                "qc_overall": overall,
                "last_error": error,
                "published_path": None,
            }
            if task["status"] == NEEDS_REVIEW:
                conn.execute(
                    """UPDATE tasks SET final_path=?, qc_json=?, qc_overall=?,
                           last_error=?, published_path=NULL, version=version+1,
                           updated_at=? WHERE id=?""",
                    (
                        fields["final_path"], fields["qc_json"], fields["qc_overall"],
                        fields["last_error"], now_iso(), tid,
                    ),
                )
                conn.commit()
            elif can_transition(task["status"], NEEDS_REVIEW):
                if not transition(
                    conn, tid, task["status"], NEEDS_REVIEW, task["version"], **fields
                ):
                    summary["failed"] += 1
                    print(f"task {tid}: 状态已变化，跳过")
                    continue
                conn.commit()
            else:
                summary["skipped"] += 1
                print(f"task {tid}: 状态 {task['status']} 不能转人工审核，跳过")
                continue
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            try:
                written = deliver_task(cfg, conn, task, force=True, approved_by="finalize")
            except Exception as exc:  # noqa: BLE001
                summary["failed"] += 1
                print(f"task {tid}: 写 AI成品失败: {exc}")
                continue
            if written.get("skipped"):
                summary["skipped"] += 1
            else:
                summary["delivered"] += 1
                print(f"task {tid}: -> {written.get('ai')}")
    finally:
        conn.close()
    return summary
