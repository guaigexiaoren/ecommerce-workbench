"""人工通过后：最终成品复制到货号确认图，并保留可回滚的备份。"""
from __future__ import annotations

import hashlib
import json
import shutil
from datetime import datetime
from pathlib import Path

from . import deliver
from .config import Config
from .util import atomic_write, is_image, now_iso, save_jpeg_atomic, sha256_file

CONFIRM_DIR = "确认图"


def _sku_dir(task) -> Path:
    return deliver.sku_dir(task)


def _stem(task) -> str:
    return deliver.stem(task)


def _ai_dir(task) -> Path:
    return _sku_dir(task) / "AI成品"


def resolve_task_final(cfg: Config, task) -> Path | None:
    """DB 路径优先，缺失时按模特 stem 到成品目录兜底。"""
    for key in ("final_path", "published_path"):
        raw = task[key] if key in task.keys() else None
        if raw and Path(raw).is_file():
            return Path(raw)
    stem = _stem(task)
    for name in ("成功对比图", "人工审核", CONFIRM_DIR):
        directory = _ai_dir(task) / name
        if not directory.is_dir():
            continue
        candidates = [
            p for p in directory.glob(f"{stem}_AI*")
            if p.is_file() and is_image(p) and "_对比" not in p.name
        ]
        if candidates:
            return max(candidates, key=lambda p: p.stat().st_mtime)
    return None


def resolve_task_nas_final(task) -> Path | None:
    """审核台展示用：只找 NAS 成品目录里的当前成品，不回退本机 run 产物。"""
    stem = _stem(task)
    candidates = []
    priorities = {CONFIRM_DIR: 2, "成功对比图": 1, "人工审核": 1}
    for name in (CONFIRM_DIR, "成功对比图", "人工审核"):
        directory = _ai_dir(task) / name
        if not directory.is_dir():
            continue
        for path in directory.glob(f"{stem}_AI*"):
            if not path.is_file() or not is_image(path) or "_对比" in path.name:
                continue
            try:
                mtime = path.stat().st_mtime_ns
            except OSError:
                continue
            candidates.append((priorities[name], mtime, path))
    if not candidates:
        return None
    return max(candidates, key=lambda item: (item[0], item[1]))[2]


def nas_unc_path(cfg: Config, local_path: str | Path) -> str:
    """把 cfg.root 下的本地挂载路径转换成 Windows UNC 路径。"""
    base = str(getattr(cfg, "nas_unc_root", "") or "").strip().rstrip("\\/")
    if not base:
        return ""
    try:
        rel = Path(local_path).resolve().relative_to(Path(cfg.root).resolve())
    except (OSError, ValueError):
        return ""
    if not rel.parts:
        return base
    return base + "\\" + "\\".join(rel.parts)


def _target_path(task, final: Path) -> Path:
    suffix = final.suffix.lower()
    if suffix not in (".jpg", ".jpeg", ".png"):
        suffix = ".jpg"
    return _ai_dir(task) / CONFIRM_DIR / f"{_stem(task)}_AI{suffix}"


def _archive_existing(sku_dir: Path, stem: str, cfg: Config) -> list[str]:
    confirm = sku_dir / "AI成品" / CONFIRM_DIR
    files = [
        p for p in confirm.glob(f"{stem}_AI*")
        if p.is_file() and is_image(p)
    ]
    if not files:
        return []
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = cfg.run_dir / "backup" / "confirm_stale" / stamp / sku_dir.name
    backup.mkdir(parents=True, exist_ok=True)
    archived = []
    for path in files:
        target = backup / path.name
        n = 1
        while target.exists():
            target = backup / f"{path.stem}_{n}{path.suffix}"
            n += 1
        shutil.move(str(path), str(target))
        archived.append(str(target))
    return archived


def copy_final_to_confirm(cfg: Config, task, final: Path,
                          approved_by: str = "web") -> dict:
    """复制最终成品到确认图；内容相同幂等，内容变化先备份旧图。"""
    final = Path(final)
    if not final.is_file():
        raise FileNotFoundError(f"最终成品不存在: {final}")
    sku_dir = _sku_dir(task)
    target = _target_path(task, final)
    target.parent.mkdir(parents=True, exist_ok=True)

    source_hash = sha256_file(final)
    if target.is_file() and sha256_file(target) == source_hash:
        return {"target": str(target), "copied": False, "archived": []}

    archived = _archive_existing(sku_dir, _stem(task), cfg)
    data = final.read_bytes()
    try:
        if target.suffix.lower() in (".jpg", ".jpeg", ".png"):
            atomic_write(target, data)
        else:
            save_jpeg_atomic(target, data)
    except Exception:
        for raw in archived:
            path = Path(raw)
            if path.is_file():
                shutil.move(str(path), str(target.parent / path.name))
        raise

    sidecar = (
        cfg.run_dir / "confirmed" / str(task["project"])
        / str(task["task_type"] or "未分类") / str(task["sku"])
        / f"{_stem(task)}.json"
    )
    atomic_write(sidecar, json.dumps({
        "task_id": task["id"],
        "task_key": task["task_key"],
        "project": task["project"],
        "sku": task["sku"],
        "final": str(final),
        "target": str(target),
        "sha256": source_hash,
        "approved_by": approved_by,
        "archived": archived,
        "created_at": now_iso(),
    }, ensure_ascii=False, indent=2).encode())
    return {"target": str(target), "copied": True, "archived": archived}


def restore_confirm(result: dict | None) -> None:
    """状态迁移失败时撤销刚写入的确认图，并恢复归档。"""
    if not result or not result.get("copied"):
        return
    target = Path(result.get("target") or "")
    if target.is_file():
        target.unlink()
    for raw in result.get("archived") or []:
        path = Path(raw)
        if path.is_file():
            shutil.move(str(path), str(target.parent / path.name))


def sync_group_confirm(cfg: Config, tasks, approved_by: str = "web") -> list[dict]:
    """对已通过但缺确认图的任务补写；幂等。"""
    results = []
    confirmed = {
        p.name.split("_AI", 1)[0]
        for p in (_ai_dir(t) / CONFIRM_DIR).glob("*_AI*")
        if p.is_file()
    } if tasks else set()
    for task in tasks:
        if task["status"] != "DONE":
            continue
        if _stem(task) in confirmed:
            continue
        final = resolve_task_final(cfg, task)
        if not final:
            results.append({"task_id": task["id"], "copied": False,
                            "error": "无最终成品"})
            continue
        try:
            result = copy_final_to_confirm(cfg, task, final, approved_by)
            results.append({"task_id": task["id"], **result})
        except Exception as exc:  # noqa: BLE001
            results.append({"task_id": task["id"], "copied": False,
                            "error": str(exc)})
    return results
