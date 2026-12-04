"""扫描 项目/货号，按 衣服图/上装|下装 自动判断任务类型。"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from . import db
from .config import Config
from .models import make_task_key
from .roles import (
    CLOTHING_DIR, FACE_DIR, MODEL_DIR, PAUSE_FILE, TASK_TYPES,
    check_counts, counts, detect_task_type, model_images, scan_roles, sort_roles,
)
from .util import is_ignored, list_images, natural_key

log = logging.getLogger(__name__)


def select_faces(face_dir: Path) -> list[Path]:
    """项目级人脸：真实照片在前，AI 补充角度（AI角度/ 子目录）在后。"""
    faces = list_images(face_dir)
    ai_dir = face_dir / "AI角度"
    if ai_dir.is_dir():
        faces.extend(list_images(ai_dir))
    return faces


def _alert(conn, kind: str, project: str, sku: str | None, detail: str, summary: dict) -> None:
    if db.add_alert(conn, kind, project=project, sku=sku, detail=detail):
        summary["alerts"] += 1


@dataclass(frozen=True)
class SkuGroup:
    sku_dir: Path
    task_type: str | None


def _is_sku_dir(path: Path) -> bool:
    return (
        (path / CLOTHING_DIR).is_dir()
        or (path / MODEL_DIR).is_dir()
        or (path / PAUSE_FILE).exists()
    )


def _iter_sku_groups(project_dir: Path) -> Iterator[SkuGroup]:
    """项目下直接遍历货号；上装/下装/套装 是保留名，不再作为分类层。"""
    for child in sorted(project_dir.iterdir(), key=lambda p: natural_key(p.name)):
        if not child.is_dir() or is_ignored(child.name):
            continue
        if child.name == FACE_DIR or child.name in TASK_TYPES:
            continue
        if _is_sku_dir(child):
            yield SkuGroup(child, detect_task_type(child))


def _inspect_sku(cfg: Config, group: SkuGroup, face_count: int) -> dict:
    models = model_images(group.sku_dir)
    paused = (group.sku_dir / PAUSE_FILE).exists()
    if group.task_type is None:
        return {
            "models": models,
            "roles": [],
            "unknown": [],
            "counts": counts([]),
            "errors": ["task_type_unknown"],
            "paused": paused,
        }
    roles, unknown = scan_roles(group.sku_dir, group.task_type)
    c = counts(roles)
    return {
        "models": models,
        "roles": roles,
        "unknown": unknown,
        "counts": c,
        "errors": check_counts(cfg, roles, len(models), face_count),
        "paused": paused,
    }


def preflight_once(cfg: Config,
                   projects: list[str] | None = None,
                   skus: list[str] | None = None) -> list[dict]:
    """只检查素材是否齐全、预计付费调用，不建任务、不调用模型。"""
    root = Path(cfg.root)
    project_filter = set(projects or [])
    sku_filter = set(skus or [])
    rows: list[dict] = []
    if not root.is_dir():
        return rows

    for project_dir in sorted(root.iterdir(), key=lambda p: natural_key(p.name)):
        if not project_dir.is_dir() or is_ignored(project_dir.name):
            continue
        project = project_dir.name
        if project_filter and project not in project_filter:
            continue
        faces = select_faces(project_dir / FACE_DIR)
        groups = list(_iter_sku_groups(project_dir))
        legacy_dirs = [t for t in TASK_TYPES if (project_dir / t).is_dir()]
        if legacy_dirs and not groups:
            rows.append({
                "project": project,
                "task_type": "旧结构",
                "sku": "",
                "models": 0,
                "whole": 0,
                "detail": 0,
                "total": 0,
                "faces": len(faces),
                "estimated_image_calls": 0,
                "estimated_text_calls": 0,
                "paused": False,
                "errors": ["legacy_layout_removed"],
                "unknown_roles": [],
                "ready": False,
            })
            continue
        for group in groups:
            sku = group.sku_dir.name
            if sku_filter and sku not in sku_filter:
                continue
            info = _inspect_sku(cfg, group, len(faces))
            models = info["models"]
            c = info["counts"]
            rows.append({
                "project": project,
                "task_type": group.task_type or "未判定",
                "sku": sku,
                "models": len(models),
                "whole": c["whole"],
                "detail": c["detail"],
                "total": c["total"],
                "faces": len(faces),
                "estimated_image_calls": len(models),
                "estimated_text_calls": len(models) * 3,
                "paused": info["paused"],
                "errors": info["errors"],
                "unknown_roles": info["unknown"],
                "ready": (
                    group.task_type is not None
                    and bool(models)
                    and not info["errors"]
                    and not info["paused"]
                ),
            })
    return rows


def scan_once(cfg: Config, conn,
              projects: list[str] | None = None,
              skus: list[str] | None = None) -> dict:
    root = Path(cfg.root)
    summary = {"projects": 0, "skus": 0, "created": 0, "skipped": 0, "alerts": 0}
    project_filter = set(projects or [])
    sku_filter = set(skus or [])

    if not root.is_dir():
        _alert(conn, "nas_down", "", None, f"根目录不可访问: {root}", summary)
        conn.commit()
        return summary

    now = time.time()

    for project_dir in sorted(root.iterdir(), key=lambda p: natural_key(p.name)):
        if not project_dir.is_dir() or is_ignored(project_dir.name):
            continue
        project = project_dir.name
        if project_filter and project not in project_filter:
            continue
        summary["projects"] += 1

        groups = list(_iter_sku_groups(project_dir))
        legacy_dirs = [t for t in TASK_TYPES if (project_dir / t).is_dir()]
        if legacy_dirs and not groups:
            _alert(
                conn, "legacy_layout_removed", project, None,
                "旧结构 项目/上装|下装|套装/货号 已不再支持；请把货号直接放到项目下，"
                "并在 衣服图/上装、衣服图/下装 中放图片。",
                summary,
            )
            continue

        faces = select_faces(project_dir / FACE_DIR)
        if not faces:
            _alert(conn, "face_missing", project, None, f"{project}/{FACE_DIR}/ 没有图片", summary)
            continue
        if len(faces) < cfg.min_face_images:
            _alert(
                conn, "face_too_few", project, None,
                f"{project}/{FACE_DIR}/ 只有 {len(faces)} 张，建议至少 {cfg.min_face_images} 张不同角度",
                summary,
            )
            continue
        face_hashes = [db.get_or_create_hash(conn, p, "face") for p in faces]

        for group in groups:
            sku = group.sku_dir.name
            if sku_filter and sku not in sku_filter:
                continue

            if (group.sku_dir / PAUSE_FILE).exists():
                summary["skipped"] += 1
                continue

            if group.task_type is None:
                _alert(
                    conn, "task_type_unknown", project, sku,
                    "无法判断任务类型：请在 衣服图/上装/ 或 衣服图/下装/ 中放图片；"
                    "两边都有图按套装，空文件夹不算。",
                    summary,
                )
                continue

            info = _inspect_sku(cfg, group, len(faces))
            models = info["models"]
            if not models:
                _alert(conn, "model_missing", project, sku, f"{group.sku_dir}/{MODEL_DIR}/ 没有图片", summary)
                continue

            if info["unknown"]:
                _alert(
                    conn, "unknown_role", project, sku,
                    "、".join(info["unknown"]),
                    summary,
                )

            c = info["counts"]
            if info["errors"]:
                for err in info["errors"]:
                    _alert(
                        conn, err, project, sku,
                        f"白底图={c['whole']} 细节={c['detail']} 合计={c['total']} "
                        f"模特={len(models)} 人脸={len(faces)}",
                        summary,
                    )
                continue

            roles = info["roles"]
            inputs = [Path(r.path) for r in roles] + models + faces
            if any(now - p.stat().st_mtime < cfg.settle_seconds for p in inputs):
                summary["skipped"] += 1
                continue

            for role in roles:
                role.sha256 = db.get_or_create_hash(conn, role.path, "clothing")
            model_hashes = {str(p): db.get_or_create_hash(conn, p, "model") for p in models}
            ordered = sort_roles(roles)
            clothing_paths = [r.path for r in ordered]
            clothing_hashes = [r.sha256 for r in ordered]
            clothing_roles = [r.as_dict() for r in ordered]

            summary["skus"] += 1
            for model in models:
                model_hash = model_hashes[str(model)]
                task_key = make_task_key(
                    project, sku, group.task_type, face_hashes, model_hash,
                    clothing_roles,
                    generation_mode=cfg.generation_mode,
                    prompt_version=cfg.prompt_version,
                )
                exists = conn.execute(
                    "SELECT 1 FROM tasks WHERE task_key=?", (task_key,)
                ).fetchone()
                if exists:
                    summary["skipped"] += 1
                    continue
                db.insert_task(
                    conn,
                    task_key=task_key,
                    project=project,
                    sku=sku,
                    model_path=str(model),
                    model_hash=model_hash,
                    face_path=str(faces[0]),
                    face_hash=face_hashes[0],
                    face_paths=[str(p) for p in faces],
                    face_hashes=face_hashes,
                    clothing_paths=clothing_paths,
                    clothing_hashes=clothing_hashes,
                    task_type=group.task_type,
                    clothing_roles=clothing_roles,
                    generation_mode=cfg.generation_mode,
                    prompt_version=cfg.prompt_version,
                )
                summary["created"] += 1
                log.info(
                    "新任务 %s/%s/%s/%s key=%s",
                    project, group.task_type, sku, model.name, task_key,
                )

    conn.commit()
    if summary["created"]:
        log.info("扫描完成: %s", summary)
    return summary
