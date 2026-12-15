"""货号组：从 tasks + 文件系统聚合审核/后段状态。"""
from __future__ import annotations

import base64
import json
import re
from collections import Counter
from pathlib import Path

from . import deliver, psd_slices
from .config import Config
from .confirm_order import order_mtime, ordered_confirmed_images
from .models import manual_redo_state
from .util import list_images, natural_key

RUNNING = {"PROMPT_RUNNING", "GENERATE_RUNNING", "QC_RUNNING"}
RATIOS = ("1比1", "3比4", "9比16")
STAGE_LABELS = {
    "running": "生成中",
    "blocked": "计费不明",
    "review": "待人工",
    "pending": "待开始",
    "redo": "重做排队",
    "approved": "已通过·待后段",
    "missing_confirm": "待补确认图",
    "no_usable": "无可用图",
    "complete": "已完成",
}


def encode_group_id(project: str, date: str, sku: str) -> str:
    raw = json.dumps([project, date, sku], ensure_ascii=False).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_group_id(token: str) -> tuple[str, str, str] | None:
    try:
        padded = token + "=" * (-len(token) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        value = json.loads(raw.decode("utf-8"))
        if isinstance(value, list) and len(value) == 3:
            return str(value[0]), str(value[1]), str(value[2])
    except (ValueError, TypeError, UnicodeDecodeError):
        pass
    return None


def derive_date(cfg: Config, task) -> str:
    sku_dir = deliver.sku_dir(task)
    parent = sku_dir.parent
    project_root = Path(cfg.root) / str(task["project"])
    if parent == project_root:
        return ""
    if parent.name in ("上装", "下装", "套装"):
        return ""
    if cfg.layout == "project_date" or parent.parent == project_root:
        return parent.name
    return ""


def group_identity(cfg: Config, task) -> tuple[str, str, str]:
    return str(task["project"]), derive_date(cfg, task), str(task["sku"])


def _read_json(value, default):
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _confirmed(sku_dir: Path) -> list[Path]:
    return ordered_confirmed_images(sku_dir)


def _images(directory: Path) -> list[Path]:
    return list_images(directory)


def scan_artifacts(sku_dir: Path) -> dict:
    ai = sku_dir / "AI成品"
    confirm_dir = ai / "确认图"
    detail_dir = confirm_dir / "详情页"
    stat_cache: dict[Path, object] = {}

    def stat_of(path: Path):
        if path not in stat_cache:
            try:
                stat_cache[path] = path.stat()
            except OSError:
                stat_cache[path] = None
        return stat_cache[path]

    confirmed = _confirmed(sku_dir)
    success = [
        p for p in _images(ai / "成功对比图")
        if "_对比" not in p.name
    ]
    review = [
        p for p in _images(ai / "人工审核")
        if "_对比" not in p.name
    ]
    detail_jpg = detail_dir / f"{sku_dir.name}_详情页.jpg"
    detail_psd = detail_dir / f"{sku_dir.name}_详情页.psd"
    detail_psb = detail_dir / f"{sku_dir.name}_详情页.psb"
    slice_expected = (
        psd_slices.expected_slice_count(detail_jpg)
        if detail_jpg.is_file() else psd_slices.LEGACY_SLICE_COUNT
    )
    slices = [detail_dir / "切片" / f"{i}.jpg" for i in range(1, slice_expected + 1)]
    ratios = {
        ratio: _images(confirm_dir / ratio)
        for ratio in RATIOS
    }
    confirm_stems = {p.name.split("_AI", 1)[0] for p in confirmed}
    confirm_mtimes = {}
    for src in confirmed:
        src_st = stat_of(src)
        if src_st is not None:
            confirm_mtimes[src] = src_st.st_mtime
    ratio_done = {}
    ratio_old = {}
    for ratio in RATIOS:
        out_by_name = {p.name: p for p in ratios[ratio]}
        done = 0
        old = False
        for src in confirmed:
            out = out_by_name.get(f"{src.stem}.jpg")
            if out is None:
                continue
            done += 1
            out_st = stat_of(out)
            src_mtime = confirm_mtimes.get(src)
            if out_st is not None and src_mtime is not None and out_st.st_mtime < src_mtime:
                old = True
        ratio_done[ratio] = done
        ratio_old[ratio] = old
    detail_jpg_st = stat_of(detail_jpg)
    detail_psd_st = stat_of(detail_psd)
    detail_psb_st = stat_of(detail_psb)
    detail_done = bool(detail_jpg_st and (detail_psd_st or detail_psb_st))
    source_mtimes = list(confirm_mtimes.values())
    saved_order_mtime = order_mtime(sku_dir)
    if saved_order_mtime:
        source_mtimes.append(saved_order_mtime)
    detail_old = bool(
        source_mtimes and detail_jpg_st
        and detail_jpg_st.st_mtime < max(source_mtimes)
    )
    slice_stats = [(p, stat_of(p)) for p in slices]
    slice_done = sum(1 for _, st in slice_stats if st is not None)
    slice_old = bool(
        detail_jpg_st
        and any(st is not None and st.st_mtime < detail_jpg_st.st_mtime
                for _, st in slice_stats)
    )
    return {
        "sku_dir": str(sku_dir),
        "success": success,
        "review": review,
        "confirmed": confirmed,
        "confirm_stems": confirm_stems,
        "ratios": ratios,
        "ratio_done": ratio_done,
        "ratio_old": ratio_old,
        "detail_jpg": detail_jpg if detail_jpg_st else None,
        "detail_psd": detail_psd if detail_psd_st else (
            detail_psb if detail_psb_st else None
        ),
        "detail_done": detail_done,
        "detail_old": detail_old,
        "slices": slices,
        "slice_expected": slice_expected,
        "slice_done": slice_done,
        "slice_old": slice_old,
        "confirmed_stems": confirm_stems,
    }


def _finals_from_artifacts(tasks: list, arts: dict) -> dict:
    chosen = {}
    for priority, files in (
        (2, arts["confirmed"]),
        (1, arts["success"]),
        (1, arts["review"]),
    ):
        for path in files:
            name = path.name
            if "_AI" not in name or "_对比" in name:
                continue
            stem = name.split("_AI", 1)[0]
            try:
                mtime = path.stat().st_mtime_ns
            except OSError:
                continue
            candidate = (priority, mtime, path)
            prev = chosen.get(stem)
            if prev is None or candidate[:2] > prev[:2]:
                chosen[stem] = candidate
    finals = {}
    for task in tasks:
        match = chosen.get(deliver.stem(task))
        finals[task["id"]] = match[2] if match else None
    return finals


def _task_stage(task, final: Path | None, confirm_stems: set[str]) -> str:
    status = str(task["status"])
    stem = deliver.stem(task)
    if status in RUNNING:
        return "running"
    if status == "UNKNOWN_BILLING":
        return "blocked"
    if status == "NEEDS_REVIEW":
        if not final:
            return "no_final"
        if stem in confirm_stems:
            return "confirmed_historical"
        return "review"
    if status == "REDO_QUEUED":
        return "redo"
    if status == "DONE":
        return "done"
    if status == "ABANDONED":
        return "abandoned"
    return "pending"


def _post_summary(arts: dict) -> dict:
    n = len(arts["confirmed"])
    ratios_ok = n > 0 and all(arts["ratio_done"][r] == n for r in RATIOS)
    ratios_stale = any(arts["ratio_old"].values())
    return {
        "ratios": {
            "done": min(arts["ratio_done"].values()) if n else 0,
            "expected": n,
            "by_ratio": arts["ratio_done"],
            "complete": ratios_ok,
            "stale": ratios_stale,
        },
        "detail": {
            "done": arts["detail_done"],
            "jpg": bool(arts["detail_jpg"]),
            "psd": bool(arts["detail_psd"]),
            "stale": arts["detail_old"],
        },
        "slices": {
            "done": arts["slice_done"],
            "expected": arts["slice_expected"],
            "complete": arts["slice_done"] >= arts["slice_expected"],
            "stale": arts["slice_old"],
        },
    }


def _complete(tasks: list, arts: dict, post: dict) -> bool:
    confirm_stems = arts["confirm_stems"]
    settled = all(
        str(t["status"]) in ("DONE", "ABANDONED")
        or (
            str(t["status"]) == "NEEDS_REVIEW"
            and deliver.stem(t) in confirm_stems
        )
        for t in tasks
    )
    done_missing = any(
        str(t["status"]) == "DONE" and deliver.stem(t) not in confirm_stems
        for t in tasks
    )
    return bool(
        settled
        and not done_missing
        and arts["confirmed"]
        and post["ratios"]["complete"]
        and not post["ratios"]["stale"]
        and post["detail"]["done"]
        and not post["detail"]["stale"]
        and post["slices"]["complete"]
        and not post["slices"]["stale"]
    )


def summarize_group(cfg: Config, tasks: list) -> dict:
    first = tasks[0]
    project, date, sku = group_identity(cfg, first)
    sku_dir = deliver.sku_dir(first)
    arts = scan_artifacts(sku_dir)
    finals = _finals_from_artifacts(tasks, arts)
    stages = [_task_stage(t, finals[t["id"]], arts["confirm_stems"]) for t in tasks]
    counts = Counter(stages)
    post = _post_summary(arts)
    done_tasks = sum(1 for t in tasks if str(t["status"]) == "DONE")
    missing_confirm = sum(
        1 for t in tasks
        if str(t["status"]) == "DONE" and deliver.stem(t) not in arts["confirm_stems"]
    )
    task_types = [str(t["task_type"] or "") for t in tasks if t["task_type"]]
    task_type = Counter(task_types).most_common(1)[0][0] if task_types else ""
    complete = _complete(tasks, arts, post)
    if counts["running"]:
        stage = "running"
    elif counts["blocked"]:
        stage = "blocked"
    elif counts["review"] or counts["no_final"]:
        stage = "review"
    elif counts["redo"]:
        stage = "redo"
    elif counts["pending"]:
        stage = "pending"
    elif complete:
        stage = "complete"
    elif arts["confirmed"]:
        stage = "approved"
    elif done_tasks and not arts["confirmed"]:
        stage = "missing_confirm"
    elif all(str(t["status"]) == "ABANDONED" for t in tasks) or not any(finals.values()):
        stage = "no_usable"
    else:
        stage = "pending"
    thumbs = []
    for p in arts["confirmed"][:4]:
        thumbs.append({"kind": "confirm", "name": p.name})
    if len(thumbs) < 4:
        for p in (arts["success"] + arts["review"])[:4 - len(thumbs)]:
            kind = "success" if p in arts["success"] else "review"
            thumbs.append({"kind": kind, "name": p.name})
    if not thumbs:
        try:
            model_version = str(Path(str(first["model_path"])).stat().st_mtime_ns)
        except OSError:
            model_version = "0"
        thumbs.append({"kind": "model", "task_id": first["id"], "v": model_version})
    updated = max((str(t["updated_at"] or "") for t in tasks), default="")
    return {
        "group_id": encode_group_id(project, date, sku),
        "project": project,
        "date": date,
        "sku": sku,
        "task_type": task_type,
        "task_type_mismatch": len(set(task_types)) > 1,
        "stage": stage,
        "stage_label": STAGE_LABELS.get(stage, stage),
        "counts": {
            "total": len(tasks),
            "done": counts["done"] + counts["confirmed_historical"],
            "review": counts["review"],
            "running": counts["running"],
            "unknown": counts["blocked"],
            "abandoned": counts["abandoned"],
            "pending": counts["pending"],
            "redo": counts["redo"],
            "no_final": counts["no_final"],
        },
        "usable": {
            "confirm_images": len(arts["confirmed"]),
            "done_tasks": done_tasks,
            "missing_confirm": missing_confirm,
            "historical": counts["confirmed_historical"],
        },
        "post": post,
        "complete": complete,
        "status_sync_required": counts["confirmed_historical"] > 0,
        "updated_at": updated,
        "thumbs": thumbs,
        "sku_dir": str(sku_dir),
        "_tasks": tasks,
        "_arts": arts,
        "_finals": finals,
    }


def aggregate_groups(cfg: Config, conn, *, status: str = "all",
                     project: str = "", projects: list[str] | None = None,
                     date: str = "", q: str = "",
                     date_from: str = "", date_to: str = "",
                     limit: int = 50, offset: int = 0) -> dict:
    where, params = [], []
    if project:
        where.append("project=?")
        params.append(project)
    if projects is not None:
        if not projects:
            where.append("0")
        else:
            marks = ",".join("?" for _ in projects)
            where.append(f"project IN ({marks})")
            params.extend(str(p) for p in projects)
    sql = "SELECT * FROM tasks"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += " ORDER BY id"
    rows = conn.execute(sql, params).fetchall()
    grouped: dict[tuple, list] = {}
    for row in rows:
        grouped.setdefault(group_identity(cfg, row), []).append(row)
    groups = [summarize_group(cfg, tasks) for tasks in grouped.values()]
    dates = sorted(
        {g["date"] for g in groups if g["date"]},
        key=natural_key, reverse=True,
    )
    summary = {
        "total": len(groups),
        "review": sum(1 for g in groups if g["stage"] == "review"),
        "running": sum(1 for g in groups if g["stage"] == "running"),
        "redo": sum(1 for g in groups if g["stage"] == "redo"),
        "approved": sum(1 for g in groups if g["stage"] == "approved"),
        "complete": sum(1 for g in groups if g["stage"] == "complete"),
        "no_usable": sum(1 for g in groups if g["stage"] == "no_usable"),
    }
    if status and status != "all":
        groups = [g for g in groups if g["stage"] == status]
    if date:
        groups = [g for g in groups if g["date"] == date]
    if q:
        needle = q.lower()
        groups = [
            g for g in groups
            if needle in g["sku"].lower() or needle in g["project"].lower()
        ]
    if date_from:
        groups = [g for g in groups if g["updated_at"][:10] >= date_from]
    if date_to:
        groups = [g for g in groups if g["updated_at"][:10] <= date_to]
    groups.sort(key=lambda g: (g["updated_at"], g["group_id"]), reverse=True)
    page = groups[offset:offset + limit]
    for g in page:
        g.pop("_tasks", None)
        g.pop("_arts", None)
        g.pop("_finals", None)
    return {"groups": page, "summary": summary, "dates": dates, "limit": limit, "offset": offset}


def build_group_detail(cfg: Config, conn, group_id: str) -> dict | None:
    identity = decode_group_id(group_id)
    if not identity:
        return None
    project, date, sku = identity
    rows = conn.execute(
        "SELECT * FROM tasks WHERE project=? AND sku=? ORDER BY id",
        (project, sku),
    ).fetchall()
    tasks = [r for r in rows if derive_date(cfg, r) == date]
    if not tasks:
        return None
    summary = summarize_group(cfg, tasks)
    arts = summary.pop("_arts")
    finals = summary.pop("_finals")
    summary.pop("_tasks", None)
    ids = [t["id"] for t in tasks]
    decisions = {}
    if ids:
        marks = ",".join("?" * len(ids))
        for row in conn.execute(
            f"SELECT * FROM decisions WHERE task_id IN ({marks}) ORDER BY id",
            ids,
        ):
            decisions.setdefault(row["task_id"], []).append(dict(row))
    task_rows = []
    for task in tasks:
        final = finals[task["id"]]
        qc = _read_json(task["qc_json"], {})
        prompt = _read_json(task["prompt_json"], {})
        task_decisions = decisions.get(task["id"], [])
        stage = _task_stage(task, final, arts["confirm_stems"])
        task_rows.append({
            "id": task["id"],
            "model_name": Path(task["model_path"]).name,
            "model_path": task["model_path"],
            "status": task["status"],
            "attempt": task["attempt"],
            "qc_overall": task["qc_overall"],
            "qc_manual": bool(qc.get("overall") == "manual" or qc.get("sunglasses_manual")),
            "sunglasses_manual": bool(qc.get("sunglasses_manual")),
            "last_error": task["last_error"],
            "final": str(final) if final else None,
            "stage": stage,
            "confirmed_locked": stage == "confirmed_historical",
            "decisions": task_decisions,
            "redo_limits": manual_redo_state(task_decisions),
            "qc": qc,
            "prompt": prompt,
        })
    jobs = [
        dict(r) for r in conn.execute(
            "SELECT * FROM sku_jobs WHERE group_key=? ORDER BY id DESC LIMIT 20",
            (group_id,),
        )
    ]
    alerts = [
        dict(r) for r in conn.execute(
            "SELECT * FROM alerts WHERE resolved_at IS NULL AND project=? AND sku=? "
            "ORDER BY id DESC LIMIT 20",
            (project, sku),
        )
    ]
    return {
        **summary,
        "fs_ok": Path(summary["sku_dir"]).is_dir(),
        "tasks": task_rows,
        "artifacts": {
            "success": [p.name for p in arts["success"]],
            "review": [p.name for p in arts["review"]],
            "confirm": [p.name for p in arts["confirmed"]],
            "ratios": {r: [p.name for p in arts["ratios"][r]] for r in RATIOS},
            "detail": {
                "jpg": arts["detail_jpg"].name if arts["detail_jpg"] else None,
                "psd": arts["detail_psd"].name if arts["detail_psd"] else None,
            },
            "slices": [p.name for p in arts["slices"] if p.is_file()],
        },
        "jobs": jobs,
        "alerts": alerts,
    }
