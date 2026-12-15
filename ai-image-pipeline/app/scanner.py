"""扫描 上装/下装/套装/货号 的任务组，数量达标才建任务。"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from . import db
from .config import Config
from .models import make_task_key
from .roles import (
    AI_DIR, CLOTHING_DIR, FACE_DIR, MODEL_DIR, PAUSE_FILE, TASK_TYPES,
    check_counts, counts, model_images, scan_roles, scan_roles_project_date,
    sort_roles,
)
from .util import is_ignored, list_images, natural_key

log = logging.getLogger(__name__)


def _as_tuple(value) -> tuple[str, ...]:
    if not value:
        return ()
    if isinstance(value, str):
        value = [value]
    return tuple(str(x).strip() for x in value if str(x).strip())


@dataclass(frozen=True)
class ScanScope:
    projects: tuple[str, ...]
    dates: tuple[str, ...] = ()
    skus: tuple[str, ...] = ()

    def allows(self, project: str, date: str, sku: str) -> bool:
        if project not in self.projects:
            return False
        if self.dates and date not in self.dates:
            return False
        if self.skus and sku not in self.skus:
            return False
        return True

    def as_dict(self) -> dict:
        return {
            "projects": list(self.projects),
            "dates": list(self.dates),
            "skus": list(self.skus),
        }


def scope_from_options(options: dict | None) -> ScanScope | None:
    options = options or {}
    opts = options.get("scan") or {}
    projects = _as_tuple(opts.get("projects") or options.get("scan_projects"))
    if not projects:
        return None
    return ScanScope(
        projects=projects,
        dates=_as_tuple(opts.get("dates") or options.get("scan_dates")),
        skus=_as_tuple(opts.get("skus") or options.get("scan_skus")),
    )


def _is_settling(cfg: Config, roles, models, faces, now: float) -> bool:
    if cfg.settle_seconds <= 0:
        return False
    paths = [Path(r.path) for r in roles] + list(models) + list(faces)
    for path in paths:
        try:
            if now - path.stat().st_mtime < cfg.settle_seconds:
                return True
        except OSError:
            continue
    return False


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


def _fixed_face_dir(cfg: Config, project: str, project_dir: Path) -> Path:
    """新目录：人脸在 固定资料库/人脸库/<名字>人脸图/。"""
    if cfg.layout == "project_date" and cfg.fixed_library:
        name = cfg.face_name or project
        return Path(cfg.fixed_library) / "人脸库" / f"{name}人脸图"
    return project_dir / FACE_DIR


def _iter_sku_dirs(project_dir: Path, dates: list[str] | None = None):
    """新目录：项目/日期/货号；也兼容项目/货号。"""
    date_filter = set(dates or [])
    for child in sorted(project_dir.iterdir(), key=lambda p: natural_key(p.name)):
        if not child.is_dir() or is_ignored(child.name):
            continue
        if (child / MODEL_DIR).is_dir() or (child / CLOTHING_DIR).is_dir():
            yield child
            continue
        if date_filter and child.name not in date_filter:
            continue
        if (child / PAUSE_FILE).exists():
            continue
        for sku_dir in sorted(child.iterdir(), key=lambda p: natural_key(p.name)):
            if not sku_dir.is_dir() or is_ignored(sku_dir.name):
                continue
            if (sku_dir / MODEL_DIR).is_dir() or (sku_dir / CLOTHING_DIR).is_dir():
                yield sku_dir


def _ensure_ai_dirs(sku_dir: Path) -> None:
    for name in ("成功对比图", "人工审核", "确认图"):
        (sku_dir / AI_DIR / name).mkdir(parents=True, exist_ok=True)


def plan_sku_tasks(cfg: Config, conn, project: str, sku: str, task_type: str,
                   models: list[Path], faces: list[Path], roles,
                   face_hashes: list[str] | None = None) -> list[dict]:
    """按与扫描完全相同的 task_key 规则生成待插入任务参数。"""
    if face_hashes is None:
        face_hashes = [db.get_or_create_hash(conn, p, "face") for p in faces]
    for role in roles:
        role.sha256 = db.get_or_create_hash(conn, role.path, "clothing")
    model_hashes = {str(p): db.get_or_create_hash(conn, p, "model") for p in models}
    ordered = sort_roles(roles)
    clothing_paths = [r.path for r in ordered]
    clothing_hashes = [r.sha256 for r in ordered]
    clothing_roles = [r.as_dict() for r in ordered]
    specs = []
    for model in models:
        model_hash = model_hashes[str(model)]
        task_key = make_task_key(
            project, sku, task_type, face_hashes, model_hash, clothing_roles,
            generation_mode=cfg.generation_mode,
            prompt_version=cfg.prompt_version,
        )
        specs.append({
            "task_key": task_key,
            "project": project,
            "sku": sku,
            "model_path": str(model),
            "model_hash": model_hash,
            "face_path": str(faces[0]) if faces else None,
            "face_hash": face_hashes[0] if face_hashes else None,
            "face_paths": [str(p) for p in faces],
            "face_hashes": face_hashes,
            "clothing_paths": clothing_paths,
            "clothing_hashes": clothing_hashes,
            "task_type": task_type,
            "clothing_roles": clothing_roles,
            "generation_mode": cfg.generation_mode,
            "prompt_version": cfg.prompt_version,
        })
    return specs


def planned_tasks_for_sku(cfg: Config, conn, project: str, date: str,
                          sku: str) -> list[dict]:
    project_dir = Path(cfg.root) / project
    sku_dir = project_dir / date / sku if date else project_dir / sku
    if not sku_dir.is_dir():
        return []
    faces = select_faces(_fixed_face_dir(cfg, project, project_dir))
    models = model_images(sku_dir)
    roles, _unknown, task_type = scan_roles_project_date(sku_dir)
    if not models or task_type is None:
        return []
    return plan_sku_tasks(
        cfg, conn, project, sku, task_type, models, faces, roles,
    )


def _scan_once_project_date(cfg: Config, conn,
                            projects: list[str] | None = None,
                            skus: list[str] | None = None,
                            dates: list[str] | None = None,
                            targets: set[tuple[str, str, str]] | None = None) -> dict:
    """新目录扫描：项目/日期/货号/{模特图,衣服图,AI成品}。"""
    root = Path(cfg.root)
    project_filter = set(projects or [])
    sku_filter = set(skus or [])
    target_projects = {t[0] for t in targets} if targets is not None else None
    summary = {"projects": 0, "skus": 0, "created": 0, "skipped": 0, "alerts": 0}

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
        if target_projects is not None and project not in target_projects:
            continue
        summary["projects"] += 1

        face_dir = _fixed_face_dir(cfg, project, project_dir)
        faces = select_faces(face_dir)
        if not faces:
            _alert(conn, "face_missing", project, None, f"{face_dir}/ 没有图片", summary)
            continue
        if len(faces) < cfg.min_face_images:
            _alert(
                conn, "face_too_few", project, None,
                f"{face_dir}/ 只有 {len(faces)} 张，至少需要 {cfg.min_face_images} 张",
                summary,
            )
            continue
        if len(faces) > 1:
            _alert(
                conn, "face_multiple", project, None,
                f"{face_dir}/ 有 {len(faces)} 张；逻辑上只应放一张，当前用第一张: "
                + "、".join(p.name for p in faces[:5]),
                summary,
            )
        face_hashes = [db.get_or_create_hash(conn, p, "face") for p in faces]

        for sku_dir in _iter_sku_dirs(project_dir, dates):
            sku = sku_dir.name
            date = "" if sku_dir.parent == project_dir else sku_dir.parent.name
            if sku_filter and sku not in sku_filter:
                continue
            if targets is not None and (project, date, sku) not in targets:
                continue
            if (sku_dir / PAUSE_FILE).exists():
                summary["skipped"] += 1
                continue

            models = model_images(sku_dir)
            if not models:
                _alert(conn, "model_missing", project, sku,
                       f"{sku_dir}/{MODEL_DIR}/ 没有图片", summary)
                continue

            roles, unknown, task_type = scan_roles_project_date(sku_dir)
            if unknown:
                _alert(conn, "unknown_role", project, sku, "、".join(unknown), summary)
            if task_type is None:
                _alert(conn, "task_type_unknown", project, sku,
                       "上装/下装都没有白底图或细节图", summary)
                continue

            c = counts(roles)
            errors = check_counts(cfg, roles, len(models), len(faces))
            if errors:
                for err in errors:
                    _alert(
                        conn, err, project, sku,
                        f"整体={c['whole']} 细节={c['detail']} 合计={c['total']} "
                        f"模特={len(models)} 人脸={len(faces)}",
                        summary,
                    )
                continue

            if _is_settling(cfg, roles, models, faces, now):
                summary["skipped"] += 1
                continue

            specs = plan_sku_tasks(
                cfg, conn, project, sku, task_type, models, faces, roles,
                face_hashes=face_hashes,
            )
            _ensure_ai_dirs(sku_dir)
            summary["skus"] += 1
            for spec in specs:
                task_key = spec["task_key"]
                exists = conn.execute(
                    "SELECT 1 FROM tasks WHERE task_key=?", (task_key,)
                ).fetchone()
                if exists:
                    summary["skipped"] += 1
                    continue
                db.insert_task(conn, **spec)
                summary["created"] += 1
                log.info(
                    "新任务 %s/%s/%s/%s/%s key=%s",
                    project, date, task_type, sku, Path(spec["model_path"]).name, task_key,
                )

    conn.commit()
    if summary["created"]:
        log.info("扫描完成: %s", summary)
    return summary


def _preflight_project_date(cfg: Config,
                            projects: list[str] | None = None,
                            skus: list[str] | None = None,
                            dates: list[str] | None = None) -> list[dict]:
    root = Path(cfg.root)
    project_filter = set(projects or [])
    sku_filter = set(skus or [])
    rows: list[dict] = []
    if not root.is_dir():
        return rows

    now = time.time()
    for project_dir in sorted(root.iterdir(), key=lambda p: natural_key(p.name)):
        if not project_dir.is_dir() or is_ignored(project_dir.name):
            continue
        project = project_dir.name
        if project_filter and project not in project_filter:
            continue
        face_dir = _fixed_face_dir(cfg, project, project_dir)
        faces = select_faces(face_dir)
        for sku_dir in _iter_sku_dirs(project_dir, dates):
            sku = sku_dir.name
            date = "" if sku_dir.parent == project_dir else sku_dir.parent.name
            if sku_filter and sku not in sku_filter:
                continue
            models = model_images(sku_dir)
            roles, unknown, task_type = scan_roles_project_date(sku_dir)
            c = counts(roles)
            errors = check_counts(cfg, roles, len(models), len(faces))
            if not faces:
                errors.append("face_missing")
            if task_type is None:
                errors.append("task_type_unknown")
            paused = (sku_dir / PAUSE_FILE).exists()
            settling = _is_settling(cfg, roles, models, faces, now)
            ready = bool(models) and not errors and not paused and not settling
            rows.append({
                "project": project,
                "date": "" if sku_dir.parent == project_dir else sku_dir.parent.name,
                "task_type": task_type or "未判定",
                "sku": sku,
                "models": len(models),
                "whole": c["whole"],
                "detail": c["detail"],
                "total": c["total"],
                "faces": len(faces),
                "estimated_image_calls": len(models) if ready else 0,
                "estimated_text_calls": len(models) * 3 if ready else 0,
                "paused": paused,
                "settling": settling,
                "errors": errors,
                "unknown_roles": unknown,
                "ready": ready,
            })
    return rows


def scan_once(cfg: Config, conn, projects: list[str] | None = None,
              skus: list[str] | None = None,
              dates: list[str] | None = None,
              targets: set[tuple[str, str, str]] | None = None) -> dict:
    target_set = None if targets is None else set(targets)
    if cfg.layout == "project_date":
        return _scan_once_project_date(cfg, conn, projects, skus, dates, target_set)
    return _scan_once_legacy(cfg, conn, projects, skus, targets=target_set)


def _scan_once_legacy(cfg: Config, conn, projects: list[str] | None = None,
                      skus: list[str] | None = None,
                      dates: list[str] | None = None,
                      targets: set[tuple[str, str, str]] | None = None) -> dict:
    """扫描任务组；projects/skus 非空时只处理指定范围。"""
    root = Path(cfg.root)
    project_filter = set(projects or [])
    sku_filter = set(skus or [])
    target_projects = {t[0] for t in targets} if targets is not None else None
    summary = {"projects": 0, "skus": 0, "created": 0, "skipped": 0, "alerts": 0}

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
        if target_projects is not None and project not in target_projects:
            continue
        summary["projects"] += 1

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

        # 旧平铺结构：项目下直接是货号，没有 上装/下装/套装
        child_dirs = {p.name for p in project_dir.iterdir() if p.is_dir() and not is_ignored(p.name)}
        if child_dirs - {FACE_DIR, *TASK_TYPES}:
            _alert(
                conn, "layout_legacy", project, None,
                "项目下存在旧结构目录；请改成 上装/下装/套装/货号/衣服图+模特图",
                summary,
            )

        for task_type in TASK_TYPES:
            type_dir = project_dir / task_type
            if not type_dir.is_dir():
                continue
            for sku_dir in sorted(type_dir.iterdir(), key=lambda p: natural_key(p.name)):
                if not sku_dir.is_dir() or is_ignored(sku_dir.name):
                    continue
                sku = sku_dir.name
                if sku_filter and sku not in sku_filter:
                    continue
                if targets is not None and (project, "", sku) not in targets:
                    continue

                if (sku_dir / PAUSE_FILE).exists():
                    summary["skipped"] += 1
                    continue

                models = model_images(sku_dir)
                if not models:
                    _alert(conn, "model_missing", project, sku, f"{sku_dir}/{MODEL_DIR}/ 没有图片", summary)
                    continue

                roles, unknown = scan_roles(sku_dir, task_type)
                if unknown:
                    _alert(
                        conn, "unknown_role", project, sku,
                        "、".join(unknown),
                        summary,
                    )

                c = counts(roles)
                errors = check_counts(cfg, roles, len(models), len(faces))
                if errors:
                    for err in errors:
                        _alert(
                            conn, err, project, sku,
                            f"整体={c['whole']} 细节={c['detail']} 合计={c['total']} "
                            f"模特={len(models)} 人脸={len(faces)}",
                            summary,
                        )
                    continue

                if _is_settling(cfg, roles, models, faces, now):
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
                        project, sku, task_type, face_hashes, model_hash,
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
                        task_type=task_type,
                        clothing_roles=clothing_roles,
                        generation_mode=cfg.generation_mode,
                        prompt_version=cfg.prompt_version,
                    )
                    summary["created"] += 1
                    log.info(
                        "新任务 %s/%s/%s/%s key=%s",
                        project, task_type, sku, model.name, task_key,
                    )

    conn.commit()
    if summary["created"]:
        log.info("扫描完成: %s", summary)
    return summary


def preflight_once(cfg: Config, projects: list[str] | None = None,
                   skus: list[str] | None = None,
                   dates: list[str] | None = None) -> list[dict]:
    if cfg.layout == "project_date":
        return _preflight_project_date(cfg, projects, skus, dates)
    return _preflight_legacy(cfg, projects, skus)


def _preflight_legacy(cfg: Config, projects: list[str] | None = None,
                      skus: list[str] | None = None,
                      dates: list[str] | None = None) -> list[dict]:
    """只检查素材是否齐全、预计付费调用；不建任务、不调用模型。"""
    root = Path(cfg.root)
    project_filter = set(projects or [])
    sku_filter = set(skus or [])
    rows: list[dict] = []
    if not root.is_dir():
        return rows

    now = time.time()
    for project_dir in sorted(root.iterdir(), key=lambda p: natural_key(p.name)):
        if not project_dir.is_dir() or is_ignored(project_dir.name):
            continue
        project = project_dir.name
        if project_filter and project not in project_filter:
            continue
        faces = select_faces(project_dir / FACE_DIR)
        for task_type in TASK_TYPES:
            type_dir = project_dir / task_type
            if not type_dir.is_dir():
                continue
            for sku_dir in sorted(type_dir.iterdir(), key=lambda p: natural_key(p.name)):
                if not sku_dir.is_dir() or is_ignored(sku_dir.name):
                    continue
                sku = sku_dir.name
                if sku_filter and sku not in sku_filter:
                    continue
                models = model_images(sku_dir)
                roles, unknown = scan_roles(sku_dir, task_type)
                c = counts(roles)
                errors = check_counts(cfg, roles, len(models), len(faces))
                paused = (sku_dir / PAUSE_FILE).exists()
                settling = _is_settling(cfg, roles, models, faces, now)
                ready = bool(models) and not errors and not paused and not settling
                rows.append({
                    "project": project,
                    "task_type": task_type,
                    "sku": sku,
                    "models": len(models),
                    "whole": c["whole"],
                    "detail": c["detail"],
                    "total": c["total"],
                    "faces": len(faces),
                    "estimated_image_calls": len(models) if ready else 0,
                    "estimated_text_calls": len(models) * 3 if ready else 0,
                    "paused": paused,
                    "settling": settling,
                    "errors": errors,
                    "unknown_roles": unknown,
                    "ready": ready,
                })
    return rows
