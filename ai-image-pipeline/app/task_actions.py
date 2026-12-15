"""审核台与 CLI 共用的任务重做/锁定规则。"""
from __future__ import annotations

import json
from pathlib import Path

from . import deliver
from .confirm_order import confirm_key_set
from .models import (
    NEEDS_REVIEW, REDO_QUEUED, UNKNOWN_BILLING, manual_redo_state, transition,
)
from .prompts import append_feedback
from .second_edit import parse_actions
from .util import now_iso


class ActionError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def is_confirmed_locked(task) -> bool:
    if str(task["status"]) != NEEDS_REVIEW:
        return False
    sku_dir = deliver.sku_dir(task)
    return deliver.stem(task) in confirm_key_set(sku_dir)


def ensure_not_confirmed_locked(task, action_label: str) -> None:
    if is_confirmed_locked(task):
        raise ActionError(409, f"已确认的历史子任务不能{action_label}")


def apply_redo_decision(conn, task, *, action: str, note: str | None,
                        from_stage: str, actor: str) -> None:
    if action not in ("redo", "redo_with_note"):
        raise ActionError(400, f"未知操作: {action}")
    ensure_not_confirmed_locked(task, "重做")
    status = str(task["status"])
    if status not in (NEEDS_REVIEW, UNKNOWN_BILLING):
        raise ActionError(409, f"当前状态 {status} 不能重做")
    clean_note = str(note).strip() if note is not None else ""
    clean_note = clean_note or None
    if action == "redo_with_note" and not clean_note:
        raise ActionError(400, "带备注重新生成必须填写备注")
    decisions = [
        dict(row) for row in conn.execute(
            "SELECT action, actor FROM decisions WHERE task_id=?", (task["id"],)
        )
    ]
    redo_state = manual_redo_state(decisions)
    if action == "redo" and redo_state["plain"]["remaining"] <= 0:
        plain = redo_state["plain"]
        note_left = redo_state["note"]["remaining"]
        raise ActionError(
            409,
            f"普通重新生成已用完（{plain['used']}/{plain['max']}），"
            f"可使用带备注重新生成（剩 {note_left} 次）",
        )
    if action == "redo_with_note" and redo_state["note"]["remaining"] <= 0:
        used = redo_state["note"]
        raise ActionError(409, f"带备注重新生成已用完（{used['used']}/{used['max']}）")

    resume = from_stage if from_stage in ("prompt", "generate") else "generate"
    fields = {
        "attempt": 0,
        "resume_stage": resume,
        "review_note": clean_note,
        "last_error": None,
        "published_path": None,
        "next_run_at": now_iso(),
    }
    if action == "redo_with_note" and clean_note and resume == "generate":
        actions = parse_actions(clean_note)
        has_final = bool(
            task["final_path"] and Path(task["final_path"]).is_file()
        )
        if actions and has_final:
            fields["resume_stage"] = "second"
        else:
            prompts = json.loads(task["prompt_json"]) if task["prompt_json"] else {}
            qc = json.loads(task["qc_json"]) if task["qc_json"] else None
            updated = append_feedback(prompts, qc, note=clean_note, stage="one_shot")
            fields["prompt_json"] = json.dumps(updated, ensure_ascii=False)

    if not transition(conn, task["id"], status, REDO_QUEUED, task["version"], **fields):
        raise ActionError(409, "任务状态已变化，请刷新后重试")
    conn.execute(
        "INSERT INTO decisions(task_id, action, note, actor, from_status, to_status, created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (task["id"], action, clean_note, actor, status, REDO_QUEUED, now_iso()),
    )
