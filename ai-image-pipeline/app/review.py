"""局域网审核台：列表、详情、图片流、人工决策。"""
from __future__ import annotations

import hmac
import json
import logging
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from . import db, deliver, sku_groups, stage_jobs
from .config import Config
from .confirm_order import item_key, ordered_confirmed_keys, write_order_keys
from .confirm_publish import (
    copy_final_to_confirm, nas_unc_path, resolve_task_final,
    resolve_task_nas_final, restore_confirm, sync_group_confirm,
)
from .deliver import deliver_task
from .models import (
    ABANDONED, DONE, GENERATE_RUNNING, NEEDS_REVIEW, PENDING, PROMPT_RUNNING,
    QC_RUNNING, REDO_QUEUED, UNKNOWN_BILLING, manual_redo_state, transition,
)
from .pipeline import publish
from .scanner import planned_tasks_for_sku, preflight_once, scan_once
from .task_actions import (
    ActionError, apply_redo_decision, ensure_not_confirmed_locked,
    is_confirmed_locked,
)
from .util import is_image, mime_for_path, now_iso, prepare_image

log = logging.getLogger(__name__)

_GROUP_CACHE: dict = {}
_CACHE_TTL = {"list": 5.0, "detail": 3.0}
_SCAN_LOCK = threading.Lock()
_IMAGE_CONCURRENCY = 8
_IMAGE_SEMAPHORE = threading.BoundedSemaphore(_IMAGE_CONCURRENCY)
SCAN_ERROR_LABELS = {
    "model_missing": "没有模特图",
    "model_too_few": "模特图数量不足",
    "whole_missing": "缺少服装整体图",
    "detail_too_few": "细节图数量不足",
    "clothing_too_few": "服装图总数不足",
    "face_missing": "项目人脸库没有图片",
    "face_too_few": "项目人脸图数量不足",
    "task_type_unknown": "无法判定上装/下装/套装",
    "unknown_role": "存在未知细节目录",
}


def _scan_blocked_reasons(row: dict) -> list[str]:
    reasons = [SCAN_ERROR_LABELS.get(code, code) for code in (row.get("errors") or [])]
    if row.get("paused"):
        reasons.append("存在 _暂缓.txt，已暂停")
    if row.get("settling"):
        reasons.append("文件刚更新，仍在静置等待")
    return reasons


def _cache_get(cfg: Config, kind: str, key: str):
    cache_key = (str(cfg.db_path), kind, key)
    item = _GROUP_CACHE.get(cache_key)
    if not item:
        return None
    if time.monotonic() - item[0] < _CACHE_TTL[kind]:
        return item[1]
    _GROUP_CACHE.pop(cache_key, None)
    return None


def _cache_set(cfg: Config, kind: str, key: str, value) -> None:
    now = time.monotonic()
    prefix = str(cfg.db_path)
    if len(_GROUP_CACHE) > 128:
        for cache_key, item in list(_GROUP_CACHE.items()):
            if cache_key[0] == prefix and now - item[0] >= _CACHE_TTL[cache_key[1]]:
                _GROUP_CACHE.pop(cache_key, None)
    _GROUP_CACHE[(prefix, kind, key)] = (now, value)


def _cache_clear(cfg: Config) -> None:
    prefix = str(cfg.db_path)
    for key in [k for k in _GROUP_CACHE if k[0] == prefix]:
        _GROUP_CACHE.pop(key, None)


def _version(path: str | Path | None) -> str:
    if not path:
        return "0"
    try:
        return str(Path(path).stat().st_mtime_ns)
    except OSError:
        return "0"

STATUS_LABELS = {
    PENDING: "待处理",
    PROMPT_RUNNING: "分析服装/写提示词",
    GENERATE_RUNNING: "一次生成中",
    QC_RUNNING: "质检中",
    NEEDS_REVIEW: "待人工复核",
    UNKNOWN_BILLING: "计费不明",
    REDO_QUEUED: "重做排队",
    DONE: "已发布",
    ABANDONED: "已放弃",
}


class ReviewHandler(BaseHTTPRequestHandler):
    cfg: Config = None  # type: ignore[assignment]
    scan_scope = None
    project_scope = None

    # ---------- 基础 ----------
    def log_message(self, fmt, *args):
        log.debug("review %s - %s", self.address_string(), fmt % args)

    def _scope_projects(self):
        if self.project_scope is None:
            return None
        return tuple(str(p) for p in self.project_scope)

    def _project_allowed(self, project: str | None) -> bool:
        scope = self._scope_projects()
        return scope is None or (project is not None and project in scope)

    def _scope_sql(self, column: str = "project") -> tuple[str, list]:
        scope = self._scope_projects()
        if scope is None:
            return "", []
        if not scope:
            return "0", []
        marks = ",".join("?" for _ in scope)
        return f"{column} IN ({marks})", list(scope)

    def _scope_key(self) -> str:
        scope = self._scope_projects()
        return "*" if scope is None else ",".join(scope)

    def _cookie_names(self) -> tuple[str, str]:
        server = getattr(self, "server", None)
        port = server.server_address[1] if server is not None else self.cfg.review_port
        return f"review_auth_{port}", f"review_csrf_{port}"

    def _cookie(self, name: str) -> str | None:
        raw = self.headers.get("Cookie", "")
        for part in raw.split(";"):
            if "=" in part:
                key, value = part.strip().split("=", 1)
                if key == name:
                    return value
        return None

    def _auth(self, need_header: bool = False) -> bool:
        token = self.cfg.review_token
        if not token:
            return True
        auth_cookie, csrf_cookie = self._cookie_names()
        if need_header:
            supplied = self.headers.get("X-Review-Token") or self._cookie(csrf_cookie)
            return bool(supplied) and hmac.compare_digest(supplied, token)
        query_token = parse_qs(urlparse(self.path).query).get("token", [None])[0]
        supplied = query_token or self._cookie(auth_cookie) or self.headers.get("X-Review-Token")
        if query_token and hmac.compare_digest(query_token, token):
            self._set_auth_cookie = True
        return bool(supplied) and hmac.compare_digest(supplied, token)

    def _send(self, code: int, body: bytes = b"", content_type: str = "text/plain; charset=utf-8",
              cache_control: str = "no-store", extra_headers: dict | None = None):
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        for key, value in (extra_headers or {}).items():
            self.send_header(key, str(value))
        if getattr(self, "_set_auth_cookie", False):
            token = self.cfg.review_token
            auth_cookie, csrf_cookie = self._cookie_names()
            self.send_header("Set-Cookie", f"{auth_cookie}={token}; Path=/; HttpOnly; SameSite=Strict")
            self.send_header("Set-Cookie", f"{csrf_cookie}={token}; Path=/; SameSite=Strict")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _json(self, code: int, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send(code, body, "application/json; charset=utf-8")

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            obj = json.loads(raw.decode("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _serve_file(self, filename: str, content_type: str):
        path = Path(self.cfg.web_dir) / filename
        if not path.is_file():
            return self._send(404, b"not found")
        self._send(200, path.read_bytes(), content_type)

    def _path_allowed(self, path: str | Path) -> bool:
        resolved = Path(path).resolve()
        for root in (Path(self.cfg.root).resolve(), Path(self.cfg.run_dir).resolve()):
            try:
                resolved.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    # ---------- GET ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path == "/healthz":
            return self._json(200, {"ok": True})
        if not self._auth():
            return self._send(401, "unauthorized".encode())

        if path in ("/", "/index.html") or path.startswith(("/task/", "/sku/")):
            return self._serve_file("index.html", "text/html; charset=utf-8")
        if path == "/app.js":
            return self._serve_file("app.js", "application/javascript; charset=utf-8")
        if path == "/style.css":
            return self._serve_file("style.css", "text/css; charset=utf-8")
        if path == "/api/scan/preview":
            return self._api_scan_preview()
        if path == "/api/skus":
            return self._api_sku_list(parsed.query)
        if path.startswith("/api/skus/"):
            if path.endswith("/log"):
                return self._api_sku_job_log(path)
            if path.endswith("/status"):
                return self._api_sku_job_status(path)
            return self._api_sku_detail(path)
        if path == "/api/tasks":
            return self._api_task_list(parsed.query)
        if path == "/api/overview":
            return self._api_overview()
        if path.startswith("/api/tasks/"):
            return self._api_task_detail(path)
        if path.startswith("/img/sku/"):
            return self._serve_sku_image(path)
        if path.startswith("/img/"):
            return self._serve_image(path)
        return self._send(404, b"not found")

    def _task_summary(self, row) -> dict:
        return {
            "id": row["id"],
            "task_key": row["task_key"],
            "project": row["project"],
            "sku": row["sku"],
            "status": row["status"],
            "status_label": STATUS_LABELS.get(row["status"], row["status"]),
            "attempt": row["attempt"],
            "task_type": row["task_type"],
            "qc_overall": row["qc_overall"],
            "last_error": row["last_error"],
            "has_final": bool(row["final_path"]),
            "model_name": Path(row["model_path"]).name,
            "clothing_count": len(json.loads(row["clothing_paths"])),
            "updated_at": row["updated_at"],
        }

    def _api_task_list(self, query: str):
        qs = parse_qs(query)
        status = qs.get("status", ["all"])[0]
        project = qs.get("project", [""])[0].strip()
        date_from = qs.get("from", [""])[0].strip()
        date_to = qs.get("to", [""])[0].strip()
        try:
            limit = min(200, max(1, int(qs.get("limit", ["100"])[0])))
            offset = max(0, int(qs.get("offset", ["0"])[0]))
        except ValueError:
            limit, offset = 100, 0
        where: list[str] = []
        params: list = []
        if status and status != "all":
            where.append("status=?")
            params.append(status)
        scope = self._scope_projects()
        if scope is not None:
            if not scope or (project and project not in scope):
                return self._json(200, {"tasks": []})
            if project:
                where.append("project=?")
                params.append(project)
            else:
                marks = ",".join("?" for _ in scope)
                where.append(f"project IN ({marks})")
                params.extend(scope)
        elif project:
            where.append("project=?")
            params.append(project)
        if date_from:
            where.append("date(updated_at,'localtime')>=?")
            params.append(date_from)
        if date_to:
            where.append("date(updated_at,'localtime')<=?")
            params.append(date_to)
        sql = "SELECT * FROM tasks"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY id DESC LIMIT ? OFFSET ?"
        conn = db.connect(self.cfg)
        try:
            rows = conn.execute(sql, (*params, limit, offset)).fetchall()
        finally:
            conn.close()
        return self._json(200, {"tasks": [self._task_summary(r) for r in rows]})

    def _api_overview(self):
        scope = self._scope_projects()
        conn = db.connect(self.cfg)
        try:
            task_where, task_params = self._scope_sql()
            count_sql = "SELECT status, COUNT(*) AS n FROM tasks"
            if task_where:
                count_sql += " WHERE " + task_where
            count_sql += " GROUP BY status"
            counts = {
                r["status"]: r["n"]
                for r in conn.execute(count_sql, task_params)
            }
            alerts = [
                dict(r) for r in db.open_alerts(conn)
                if scope is None or r["project"] in scope
            ]
            if scope is None:
                paid = conn.execute(
                    "SELECT COUNT(*) AS n FROM api_calls "
                    "WHERE date(created_at,'localtime')=date('now','localtime') "
                    "AND state IN ('sent','succeeded','unknown')"
                ).fetchone()["n"]
                unknown = conn.execute(
                    "SELECT COUNT(*) AS n FROM api_calls WHERE state='unknown'"
                ).fetchone()["n"]
                projects = [
                    r["project"] for r in conn.execute(
                        "SELECT DISTINCT project FROM tasks ORDER BY project"
                    )
                ]
            else:
                join_where, join_params = self._scope_sql("t.project")
                paid = conn.execute(
                    "SELECT COUNT(*) AS n FROM api_calls c "
                    "JOIN tasks t ON t.id=c.task_id "
                    "WHERE date(c.created_at,'localtime')=date('now','localtime') "
                    "AND c.state IN ('sent','succeeded','unknown') "
                    f"AND {join_where}",
                    join_params,
                ).fetchone()["n"]
                unknown = conn.execute(
                    "SELECT COUNT(*) AS n FROM api_calls c "
                    "JOIN tasks t ON t.id=c.task_id "
                    f"WHERE c.state='unknown' AND {join_where}",
                    join_params,
                ).fetchone()["n"]
                projects = list(scope)
        finally:
            conn.close()
        return self._json(200, {
            "counts": counts,
            "alerts": alerts,
            "paid_calls_today": paid,
            "unknown_calls": unknown,
            "projects": projects,
            "project_scope": list(scope) if scope is not None else None,
        })

    def _api_task_detail(self, path: str):
        try:
            task_id = int(path.strip("/").split("/")[2])
        except (IndexError, ValueError):
            return self._send(400, b"bad task id")
        conn = db.connect(self.cfg)
        try:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row or not self._project_allowed(row["project"]):
                return self._send(404, b"not found")
            detail = dict(row)
            for key in (
                "clothing_paths", "clothing_hashes", "face_paths", "face_hashes",
                "clothing_roles", "garment_keywords", "length_hint", "retouch_meta",
            ):
                if detail.get(key):
                    detail[key] = json.loads(detail[key])
            for key in ("prompt_json", "qc_json", "tryon_qc_json"):
                if detail.get(key):
                    detail[key] = json.loads(detail[key])
            detail["status_label"] = STATUS_LABELS.get(row["status"], row["status"])
            detail["api_calls"] = [
                dict(r) for r in conn.execute(
                    "SELECT * FROM api_calls WHERE task_id=? ORDER BY id", (task_id,)
                )
            ]
            detail["decisions"] = [
                dict(r) for r in conn.execute(
                    "SELECT * FROM decisions WHERE task_id=? ORDER BY id", (task_id,)
                )
            ]
            detail["redo_limits"] = manual_redo_state(detail["decisions"])
            detail["confirmed_locked"] = is_confirmed_locked(row)
            nas_final = resolve_task_nas_final(row)
            detail["final_path"] = str(nas_final) if nas_final else None
            face_paths = detail.get("face_paths") or (
                [detail["face_path"]] if detail.get("face_path") else []
            )
            clothing_paths = detail.get("clothing_paths") or []
            detail["image_urls"] = {
                "model": f"/img/{task_id}/model?v={_version(row['model_path'])}",
                "final": (
                    f"/img/{task_id}/final?v={_version(nas_final)}"
                    if nas_final else None
                ),
                "face": [
                    f"/img/{task_id}/face/{i}?v={_version(path)}"
                    for i, path in enumerate(face_paths)
                ],
                "garment": [
                    f"/img/{task_id}/garment/{i}?v={_version(path)}"
                    for i, path in enumerate(clothing_paths)
                ],
            }
        finally:
            conn.close()
        return self._json(200, detail)

    def _query_width(self) -> int:
        raw = parse_qs(urlparse(self.path).query).get("w", [""])[0]
        try:
            width = int(raw)
        except (TypeError, ValueError):
            return 0
        return width if 64 <= width <= 1024 else 0

    def _image_cache_control(self, target: Path) -> str:
        supplied = parse_qs(urlparse(self.path).query).get("v", [""])[0]
        if supplied:
            if supplied == _version(target):
                return "private, max-age=31536000, immutable"
            return "no-store"
        return "private, max-age=300"

    def _image_response(self, target: Path):
        width = self._query_width()
        cache_control = self._image_cache_control(target)
        with _IMAGE_SEMAPHORE:
            if width:
                try:
                    data, mime = prepare_image(
                        target, self.cfg.cache_dir / "review_thumbs" / str(width),
                        max_edge=width,
                    )
                    return self._send(200, data, mime,
                                      cache_control=cache_control)
                except Exception:  # noqa: BLE001 - 缩略图失败退回原图
                    pass
            self._send(200, target.read_bytes(), mime_for_path(target),
                       cache_control=cache_control)

    def _group_thumb_url(self, group: dict, thumb: dict) -> str:
        gid = group["group_id"]
        kind = str(thumb.get("kind") or "")
        if kind == "model":
            return (
                f"/img/{thumb['task_id']}/model?w=240&v={thumb.get('v') or '0'}"
            )
        dirs = {"confirm": "确认图", "success": "成功对比图", "review": "人工审核"}
        path = (
            Path(group.get("sku_dir") or "") / "AI成品" / dirs.get(kind, kind)
            / str(thumb.get("name") or "")
        )
        return (
            f"/img/sku/{gid}/{kind}/{quote(str(thumb.get('name') or ''), safe='')}"
            f"?w=240&v={_version(path)}"
        )

    def _attach_group_urls(self, group: dict) -> dict:
        group["href"] = f"/sku/{group['group_id']}"
        group["thumb_urls"] = [
            self._group_thumb_url(group, t) for t in group.get("thumbs", [])
        ]
        group.pop("thumbs", None)
        group.pop("sku_dir", None)
        return group

    def _api_sku_list(self, query: str):
        qs = parse_qs(query)
        refresh = qs.get("refresh", ["0"])[0] == "1"
        cache_key = f"{self._scope_key()}|" + urlencode(sorted(
            (key, value) for key, values in qs.items()
            if key != "refresh" for value in values
        ))
        if not refresh:
            cached = _cache_get(self.cfg, "list", cache_key)
            if cached is not None:
                return self._json(200, cached)
        try:
            limit = min(200, max(1, int(qs.get("limit", ["50"])[0])))
            offset = max(0, int(qs.get("offset", ["0"])[0]))
        except ValueError:
            limit, offset = 50, 0
        scope = self._scope_projects()
        conn = db.connect(self.cfg)
        try:
            data = sku_groups.aggregate_groups(
                self.cfg, conn,
                status=qs.get("status", ["all"])[0],
                project=qs.get("project", [""])[0].strip(),
                projects=list(scope) if scope is not None else None,
                date=qs.get("date", [""])[0].strip(),
                q=qs.get("q", [""])[0].strip(),
                date_from=qs.get("from", [""])[0].strip(),
                date_to=qs.get("to", [""])[0].strip(),
                limit=limit, offset=offset,
            )
        finally:
            conn.close()
        data["groups"] = [self._attach_group_urls(g) for g in data["groups"]]
        _cache_set(self.cfg, "list", cache_key, data)
        return self._json(200, data)

    def _api_sku_detail(self, path: str):
        token = path.strip("/").split("/")[2]
        identity = sku_groups.decode_group_id(token)
        if not identity or not self._project_allowed(identity[0]):
            return self._send(404, b"not found")
        refresh = parse_qs(urlparse(self.path).query).get("refresh", ["0"])[0] == "1"
        if not refresh:
            cached = _cache_get(self.cfg, "detail", token)
            if cached is not None:
                return self._json(200, cached)
        conn = db.connect(self.cfg)
        try:
            group = sku_groups.build_group_detail(self.cfg, conn, token)
        finally:
            conn.close()
        if not group:
            return self._send(404, b"not found")
        gid = group["group_id"]
        sku_dir = Path(group.get("sku_dir") or "")
        ai_dir = sku_dir / "AI成品"
        group["nas_confirm_dir"] = nas_unc_path(
            self.cfg, ai_dir / "确认图",
        )
        group = self._attach_group_urls(group)
        for task in group.get("tasks", []):
            task["status_label"] = STATUS_LABELS.get(task["status"], task["status"])
            model_path = task.get("model_path")
            final_path = task.get("final")
            task["images"] = {
                "model": f"/img/{task['id']}/model?w=900&v={_version(model_path)}",
                "final": (
                    f"/img/{task['id']}/final?w=900&v={_version(final_path)}"
                    if final_path else None
                ),
            }
            task["has_final"] = bool(final_path)
            task.pop("model_path", None)
            task.pop("final", None)
        artifacts = group.get("artifacts", {})
        artifact_dirs = {
            "confirm": "确认图", "success": "成功对比图",
            "review": "人工审核",
        }
        for key in ("confirm", "success", "review"):
            artifacts[key] = [
                {
                    "name": name,
                    **({"key": item_key(name)} if key == "confirm" else {}),
                    "url": f"/img/sku/{gid}/{key}/{quote(name, safe='')}?w=1200"
                           f"&v={_version(ai_dir / artifact_dirs[key] / name)}",
                }
                for name in artifacts.get(key, [])
            ]
        artifacts["ratios"] = {
            ratio: [
                {
                    "name": name,
                    "url": f"/img/sku/{gid}/confirm/ratio/{quote(ratio, safe='')}/"
                           f"{quote(name, safe='')}?w=300"
                           f"&v={_version(ai_dir / '确认图' / ratio / name)}",
                }
                for name in names
            ]
            for ratio, names in artifacts.get("ratios", {}).items()
        }
        detail = artifacts.get("detail", {})
        detail_version = _version(
            ai_dir / "确认图" / "详情页" / detail["jpg"]
        ) if detail.get("jpg") else "0"
        artifacts["detail"] = {
            **detail,
            "jpg_url": (
                f"/img/sku/{gid}/confirm/detail/{quote(detail['jpg'], safe='')}"
                f"?w=1200&v={detail_version}"
                if detail.get("jpg") else None
            ),
        }
        artifacts["slices"] = [
            {
                "n": int(Path(name).stem),
                "url": f"/img/sku/{gid}/confirm/slice/{quote(name, safe='')}?w=300"
                       f"&v={_version(ai_dir / '确认图' / '详情页' / '切片' / name)}",
            }
            for name in artifacts.get("slices", [])
            if Path(name).stem.isdigit()
        ]
        for job in group.get("jobs", []):
            job["log_url"] = f"/api/skus/{gid}/jobs/{job['id']}/log"
            job["status_url"] = f"/api/skus/{gid}/jobs/{job['id']}/status"
        _cache_set(self.cfg, "detail", token, group)
        return self._json(200, group)

    def _api_sku_job_log(self, path: str):
        parts = path.strip("/").split("/")
        if len(parts) < 6:
            return self._send(404, b"not found")
        gid, job_id = parts[2], parts[4]
        identity = sku_groups.decode_group_id(gid)
        if not identity or not self._project_allowed(identity[0]):
            return self._send(404, b"not found")
        try:
            job_id_int = int(job_id)
        except ValueError:
            return self._send(400, b"bad job id")
        conn = db.connect(self.cfg)
        try:
            job = conn.execute(
                "SELECT * FROM sku_jobs WHERE id=? AND group_key=?",
                (job_id_int, gid),
            ).fetchone()
        finally:
            conn.close()
        if not job or not self._project_allowed(job["project"]):
            return self._send(404, b"not found")
        data, truncated = stage_jobs.log_tail(job)
        self._send(
            200, data, "text/plain; charset=utf-8",
            extra_headers={
                "X-Job-Status": job["status"],
                "X-Log-Truncated": "true" if truncated else "false",
            },
        )

    def _api_sku_job_status(self, path: str):
        parts = path.strip("/").split("/")
        if len(parts) < 6:
            return self._send(404, b"not found")
        gid, job_id = parts[2], parts[4]
        identity = sku_groups.decode_group_id(gid)
        if not identity or not self._project_allowed(identity[0]):
            return self._send(404, b"not found")
        try:
            job_id_int = int(job_id)
        except ValueError:
            return self._send(400, b"bad job id")
        conn = db.connect(self.cfg)
        try:
            job = conn.execute(
                "SELECT * FROM sku_jobs WHERE id=? AND group_key=?",
                (job_id_int, gid),
            ).fetchone()
        finally:
            conn.close()
        if not job or not self._project_allowed(job["project"]):
            return self._send(404, b"not found")
        progress_stage = ""
        log_data, _ = stage_jobs.log_tail(job, max_bytes=8192)
        for line in reversed(log_data.decode("utf-8", "replace").splitlines()):
            line = line.strip()
            if line.startswith("[finish] "):
                value = line.split(" ", 1)[1].strip()
                if value in ("ratios", "detail", "slices", "done"):
                    progress_stage = value
                break
        return self._json(200, {
            "id": job["id"],
            "stage": job["stage"],
            "status": job["status"],
            "exit_code": job["exit_code"],
            "error": job["error"],
            "progress_stage": progress_stage,
            "log_url": f"/api/skus/{gid}/jobs/{job['id']}/log",
        })

    def _serve_sku_image(self, path: str):
        parts = path.strip("/").split("/")
        if len(parts) < 5:
            return self._send(404, b"bad image path")
        gid = parts[2]
        identity = sku_groups.decode_group_id(gid)
        if not identity:
            return self._send(400, b"bad group id")
        project, date, sku = identity
        if not self._project_allowed(project):
            return self._send(404, b"not found")
        conn = db.connect(self.cfg)
        try:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE project=? AND sku=? ORDER BY id",
                (project, sku),
            ).fetchall()
        finally:
            conn.close()
        tasks = [r for r in rows if sku_groups.derive_date(self.cfg, r) == date]
        if not tasks:
            return self._send(404, b"not found")
        sku_dir = deliver.sku_dir(tasks[0])
        ai = sku_dir / "AI成品"
        rest = [unquote(part) for part in parts[3:]]
        kind = rest[0]
        try:
            if kind in ("confirm", "success", "review", "second") and len(rest) == 2:
                target = ai / {"confirm": "确认图", "success": "成功对比图",
                               "review": "人工审核", "second": "需二次调整"}[kind] / rest[1]
            elif kind == "confirm" and rest[1] == "ratio" and len(rest) == 4:
                target = ai / "确认图" / rest[2] / rest[3]
            elif kind == "confirm" and rest[1] == "detail" and len(rest) == 3:
                target = ai / "确认图" / "详情页" / rest[2]
            elif kind == "confirm" and rest[1] == "slice" and len(rest) == 3:
                target = ai / "确认图" / "详情页" / "切片" / rest[2]
            else:
                return self._send(404, b"unknown image slot")
        except (IndexError, KeyError):
            return self._send(404, b"bad image path")
        if not target.is_file() or not is_image(target):
            return self._send(404, b"file missing")
        try:
            target.resolve().relative_to(sku_dir.resolve())
        except ValueError:
            return self._send(403, b"forbidden")
        return self._image_response(target)

    def _serve_image(self, path: str):
        parts = path.strip("/").split("/")
        if len(parts) < 3:
            return self._send(404, b"bad image path")
        try:
            task_id = int(parts[1])
        except ValueError:
            return self._send(400, b"bad task id")
        slot = "/".join(parts[2:])

        conn = db.connect(self.cfg)
        try:
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        finally:
            conn.close()
        if not task or not self._project_allowed(task["project"]):
            return self._send(404, b"not found")

        if slot == "model":
            target = task["model_path"]
        elif slot == "face":
            target = task["face_path"]
        elif slot.startswith("face/"):
            try:
                index = int(slot.split("/", 1)[1])
                target = json.loads(task["face_paths"] or "[]")[index]
            except (ValueError, IndexError, TypeError):
                return self._send(404, b"bad face index")
        elif slot == "tryon":
            target = task["tryon_path"]
        elif slot == "final":
            target = resolve_task_nas_final(task)
            target = str(target) if target else None
        elif slot.startswith("garment/"):
            try:
                index = int(slot.split("/", 1)[1])
                target = json.loads(task["clothing_paths"])[index]
            except (ValueError, IndexError):
                return self._send(404, b"bad garment index")
        else:
            return self._send(404, b"unknown slot")

        if not target or not Path(target).exists():
            return self._send(404, b"file missing")
        if not self._path_allowed(target):
            return self._send(403, b"forbidden")
        self._image_response(Path(target))

    # ---------- POST ----------
    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if not self._auth(need_header=True):
            return self._send(403, b"forbidden")
        if path == "/api/scan":
            return self._api_scan()
        if path.startswith("/api/tasks/") and path.endswith("/decision"):
            return self._api_decision(path)
        if path.startswith("/api/skus/") and path.endswith("/confirm-order"):
            return self._api_sku_confirm_order(path)
        if path.startswith("/api/skus/") and path.endswith("/stage"):
            return self._api_sku_stage(path)
        if path.startswith("/api/skus/") and path.endswith("/sync-confirm"):
            return self._api_sku_sync_confirm(path)
        return self._send(404, b"not found")

    def _scan_preview(self, conn):
        if not getattr(self, "scan_enabled", True):
            return None, (409, "当前以任务模式运行，不支持扫描")
        scope = self.scan_scope
        if scope is None:
            return None, (409, "当前审核台未配置扫描范围")
        if self.cfg.layout != "project_date":
            return None, (409, "当前目录布局不支持审核台扫描")
        root = Path(self.cfg.root)
        if not root.is_dir():
            return None, (503, f"NAS 根目录不可访问: {root}")
        try:
            rows = preflight_once(
                self.cfg,
                list(scope.projects),
                list(scope.skus) or None,
                list(scope.dates) or None,
            )
        except OSError as exc:
            return None, (503, f"NAS 读取失败: {exc}")
        existing_by_identity: dict[tuple[str, str, str], set[str]] = {}
        for row in conn.execute("SELECT * FROM tasks").fetchall():
            identity = sku_groups.group_identity(self.cfg, row)
            existing_by_identity.setdefault(identity, set()).add(str(row["task_key"]))
        ready, blocked = [], []
        existing_count = 0
        for row in rows:
            identity = (row["project"], row["date"], row["sku"])
            existing_keys = existing_by_identity.get(identity, set())
            reasons = _scan_blocked_reasons(row)
            item = {
                "project": row["project"],
                "date": row["date"],
                "sku": row["sku"],
                "task_type": row["task_type"],
                "models": row["models"],
                "whole": row["whole"],
                "detail": row["detail"],
                "total": row["total"],
                "estimated_tasks": row["models"],
                "estimated_image_calls": row["estimated_image_calls"],
                "estimated_text_calls": row["estimated_text_calls"],
                "unknown_roles": row.get("unknown_roles") or [],
            }
            if row.get("ready") and not reasons:
                try:
                    specs = planned_tasks_for_sku(
                        self.cfg, conn, row["project"], row["date"], row["sku"],
                    )
                except OSError as exc:
                    return None, (503, f"NAS 读取失败: {exc}")
                desired_keys = {spec["task_key"] for spec in specs}
                new_count = len(desired_keys - existing_keys)
                if new_count == 0:
                    if existing_keys:
                        existing_count += 1
                        continue
                    row = dict(row)
                    row["ready"] = False
                    reasons = ["没有可创建的新任务"]
                else:
                    item.update({
                        "existing_tasks": len(existing_keys),
                        "new_tasks": new_count,
                        "estimated_tasks": new_count,
                        "estimated_image_calls": new_count,
                        "estimated_text_calls": new_count * 3,
                    })
                    ready.append(item)
                    continue
            if row.get("ready") and not reasons:
                continue
            if existing_keys:
                existing_count += 1
                continue
            item.update({
                "errors": row.get("errors") or [],
                "reasons": reasons or ["素材不满足创建条件"],
                "paused": bool(row.get("paused")),
                "settling": bool(row.get("settling")),
            })
            blocked.append(item)
        warnings = [
            f"项目目录不存在: {project}"
            for project in scope.projects
            if not (root / project).is_dir()
        ]
        totals = {
            "ready_skus": len(ready),
            "blocked_skus": len(blocked),
            "existing_skus": existing_count,
            "tasks": sum(x["estimated_tasks"] for x in ready),
            "image_calls": sum(x["estimated_image_calls"] for x in ready),
            "text_calls": sum(x["estimated_text_calls"] for x in ready),
        }
        return {
            "scope": scope.as_dict(),
            "ready": ready,
            "blocked": blocked,
            "existing": existing_count,
            "totals": totals,
            "warnings": warnings,
        }, None

    def _api_scan_preview(self):
        conn = db.connect(self.cfg)
        try:
            data, error = self._scan_preview(conn)
        finally:
            conn.close()
        if error:
            return self._json(error[0], {"error": error[1]})
        return self._json(200, data)

    def _api_scan(self):
        payload = self._read_json()
        raw_targets = payload.get("targets")
        if not isinstance(raw_targets, list) or not raw_targets:
            return self._json(400, {"error": "请至少选择一个货号"})
        scope = self.scan_scope
        if scope is None:
            return self._json(409, {"error": "当前审核台未配置扫描范围"})
        if self.cfg.layout != "project_date":
            return self._json(409, {"error": "当前目录布局不支持审核台扫描"})
        targets, seen = [], set()
        for item in raw_targets:
            if not isinstance(item, dict):
                return self._json(400, {"error": "目标格式错误"})
            project = str(item.get("project") or "").strip()
            date = str(item.get("date") or "").strip()
            sku = str(item.get("sku") or "").strip()
            names = (project, date, sku)
            if not project or not sku or any(
                "/" in value or "\\" in value or value in (".", "..")
                for value in names
            ):
                return self._json(400, {"error": "目标字段不合法"})
            if not scope.allows(project, date, sku):
                return self._json(400, {"error": f"目标不在扫描范围: {project}/{date}/{sku}"})
            key = (project, date, sku)
            if key not in seen:
                seen.add(key)
                targets.append(key)
        with _SCAN_LOCK:
            conn = db.connect(self.cfg)
            try:
                preview, error = self._scan_preview(conn)
                if error:
                    return self._json(error[0], {"error": error[1]})
                ready = {
                    (row["project"], row["date"], row["sku"])
                    for row in preview["ready"]
                }
                blocked = {
                    (row["project"], row["date"], row["sku"]): "；".join(row.get("reasons") or [])
                    for row in preview["blocked"]
                }
                accepted, dropped = [], []
                for key in targets:
                    if key in ready:
                        accepted.append(key)
                    else:
                        dropped.append({
                            "project": key[0], "date": key[1], "sku": key[2],
                            "reason": blocked.get(key, "已有任务或素材已不在目录中"),
                        })
                if not accepted:
                    return self._json(200, {
                        "ok": True, "accepted": 0, "created": 0, "skipped": 0,
                        "summary": {}, "dropped": dropped,
                    })
                try:
                    summary = scan_once(
                        self.cfg, conn,
                        projects=list(scope.projects),
                        targets=set(accepted),
                    )
                except OSError as exc:
                    conn.rollback()
                    log.exception("扫描 NAS 失败")
                    return self._json(503, {"error": f"NAS 读取失败: {exc}"})
                except Exception as exc:  # noqa: BLE001
                    conn.rollback()
                    log.exception("扫描创建任务失败")
                    return self._json(500, {"error": f"扫描失败: {exc}"})
                _cache_clear(self.cfg)
                return self._json(200, {
                    "ok": True,
                    "accepted": len(accepted),
                    "created": summary.get("created", 0),
                    "skipped": summary.get("skipped", 0),
                    "summary": summary,
                    "dropped": dropped,
                })
            finally:
                conn.close()

    def _sku_rows(self, token: str):
        identity = sku_groups.decode_group_id(token)
        if not identity:
            return None, None
        project, date, sku = identity
        if not self._project_allowed(project):
            return None, None
        conn = db.connect(self.cfg)
        try:
            rows = conn.execute(
                "SELECT * FROM tasks WHERE project=? AND sku=? ORDER BY id",
                (project, sku),
            ).fetchall()
        finally:
            conn.close()
        tasks = [r for r in rows if sku_groups.derive_date(self.cfg, r) == date]
        return tasks, identity

    def _api_sku_stage(self, path: str):
        parts = path.strip("/").split("/")
        if len(parts) < 4:
            return self._send(400, b"bad group path")
        token = parts[2]
        payload = self._read_json()
        stage = str(payload.get("stage") or "")
        force = bool(payload.get("force"))
        if stage not in stage_jobs.STAGES:
            return self._json(400, {"error": f"未知阶段: {stage}"})
        tasks, identity = self._sku_rows(token)
        if not tasks or not identity:
            return self._json(404, {"error": "货号组不存在"})
        project, date, sku = identity
        sku_dir = deliver.sku_dir(tasks[0])
        arts = sku_groups.scan_artifacts(sku_dir)
        if stage in ("ratios", "detail", "finish") and not arts["confirmed"]:
            return self._json(400, {"error": "没有确认图，请先通过子任务"})
        if stage == "slice" and not arts["detail_jpg"]:
            return self._json(400, {"error": "详情页尚未生成，不能切片"})
        conn = db.connect(self.cfg)
        try:
            try:
                job = stage_jobs.create_job(
                    self.cfg, conn,
                    group_key=token, project=project, date=date, sku=sku,
                    stage=stage, force=force, actor="web",
                )
            except RuntimeError as exc:
                current = stage_jobs.current_running(conn)
                if current:
                    return self._json(409, {"error": str(exc), "job_id": current["id"]})
                return self._json(500, {"error": str(exc)})
        finally:
            conn.close()
        stage_jobs.start_job(
            self.cfg, job, sku_dir, sku, stage, project, force,
        )
        _cache_clear(self.cfg)
        return self._json(202, {
            "job_id": job["id"], "stage": stage, "status": "RUNNING",
            "log_url": f"/api/skus/{token}/jobs/{job['id']}/log",
            "status_url": f"/api/skus/{token}/jobs/{job['id']}/status",
        })

    def _api_sku_sync_confirm(self, path: str):
        parts = path.strip("/").split("/")
        if len(parts) < 4:
            return self._send(400, b"bad group path")
        token = parts[2]
        tasks, _ = self._sku_rows(token)
        if not tasks:
            return self._json(404, {"error": "货号组不存在"})
        results = sync_group_confirm(self.cfg, tasks, approved_by="web")
        _cache_clear(self.cfg)
        return self._json(200, {"results": results})

    def _api_sku_confirm_order(self, path: str):
        parts = path.strip("/").split("/")
        if len(parts) < 4:
            return self._send(400, b"bad group path")
        token = parts[2]
        tasks, _ = self._sku_rows(token)
        if not tasks:
            return self._json(404, {"error": "货号组不存在"})
        payload = self._read_json()
        raw_keys = payload.get("keys")
        if not isinstance(raw_keys, list):
            return self._json(400, {"error": "排序数据格式错误"})
        keys, seen = [], set()
        for value in raw_keys:
            if not isinstance(value, str) or not value.strip():
                return self._json(400, {"error": "排序 key 不合法"})
            key = value.strip()
            if key in seen:
                return self._json(400, {"error": "排序存在重复图片"})
            seen.add(key)
            keys.append(key)
        sku_dir = deliver.sku_dir(tasks[0])
        current_keys = ordered_confirmed_keys(sku_dir)
        if set(keys) != set(current_keys):
            return self._json(409, {"error": "确认图已变化，请刷新后重新调整顺序"})
        conn = db.connect(self.cfg)
        try:
            running = conn.execute(
                "SELECT 1 FROM sku_jobs WHERE group_key=? AND status='RUNNING' LIMIT 1",
                (token,),
            ).fetchone()
        finally:
            conn.close()
        if running:
            return self._json(409, {"error": "该货号有后段任务在运行，完成后再调整顺序"})
        if keys == current_keys:
            return self._json(200, {"ok": True, "changed": False, "keys": keys})
        write_order_keys(sku_dir, keys)
        _cache_clear(self.cfg)
        return self._json(200, {"ok": True, "changed": True, "keys": keys})

    def _api_decision(self, path: str):
        try:
            task_id = int(path.strip("/").split("/")[2])
        except (IndexError, ValueError):
            return self._send(400, b"bad task id")
        payload = self._read_json()
        action = str(payload.get("action", ""))
        raw_note = payload.get("note")
        note = str(raw_note).strip() if raw_note is not None else ""
        note = note or None
        from_stage = str(payload.get("from_stage") or "")

        conn = db.connect(self.cfg)
        try:
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task or not self._project_allowed(task["project"]):
                return self._send(404, b"not found")
            if action in ("redo", "redo_with_note"):
                try:
                    apply_redo_decision(
                        conn, task, action=action, note=note,
                        from_stage=from_stage, actor="web",
                    )
                except ActionError as exc:
                    conn.rollback()
                    return self._json(exc.status, {"error": exc.message})
                conn.commit()
                _cache_clear(self.cfg)
                return self._json(200, {"ok": True, "status": REDO_QUEUED})
            status = task["status"]
            to_status = None
            fields: dict = {}

            confirm_result = None
            if action == "approve":
                if status != NEEDS_REVIEW:
                    return self._json(409, {"error": f"当前状态 {status} 不能通过"})
                final = resolve_task_final(self.cfg, task)
                if not final:
                    return self._json(400, {"error": "成品文件不存在，无法发布"})
                task_view = dict(task)
                task_view["final_path"] = str(final)
                published = publish(self.cfg, task_view, approved_by="web")
                if not published:
                    return self._json(400, {"error": "成品文件不存在，无法发布"})
                try:
                    confirm_result = copy_final_to_confirm(
                        self.cfg, task_view, final, approved_by="web",
                    )
                except Exception as exc:  # noqa: BLE001
                    log.exception("写确认图失败 task=%s", task_id)
                    db.add_alert(
                        conn, "confirm_copy_failed", project=task["project"],
                        sku=task["sku"], task_id=task_id, detail=str(exc)[:500],
                    )
                    return self._json(500, {"error": f"写确认图失败: {exc}"})
                to_status = DONE
                fields = {
                    "published_path": str(published),
                    "qc_overall": "manual_pass",
                    "next_run_at": None,
                }

            elif action == "abandon":
                if status in (DONE, ABANDONED):
                    return self._json(409, {"error": "任务已结束"})
                try:
                    ensure_not_confirmed_locked(task, "放弃")
                except ActionError as exc:
                    return self._json(exc.status, {"error": exc.message})
                to_status = ABANDONED
                fields = {"next_run_at": None}

            elif action == "recover_result":
                return self._json(400, {"error": "第一版暂不支持手动取回结果"})

            else:
                return self._json(400, {"error": f"未知操作: {action}"})

            if not transition(conn, task["id"], status, to_status, task["version"], **fields):
                restore_confirm(confirm_result)
                conn.rollback()
                return self._json(409, {"error": "任务状态已变化，请刷新后重试"})

            conn.execute(
                "INSERT INTO decisions(task_id, action, note, actor, from_status, to_status, created_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (task["id"], action, note, "web", status, to_status, now_iso()),
            )
            if action == "approve":
                updated = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
                try:
                    deliver_task(self.cfg, conn, updated, force=True, approved_by="web")
                except Exception as exc:  # noqa: BLE001
                    log.exception("刷新审核图失败 task=%s", task_id)
                    db.add_alert(
                        conn, "deliver_failed", project=task["project"], sku=task["sku"],
                        task_id=task_id, detail=str(exc)[:500],
                    )
            conn.commit()
            _cache_clear(self.cfg)
            return self._json(200, {"ok": True, "status": to_status})
        finally:
            conn.close()


def make_server(cfg: Config, scan_scope=None, project_scope=None,
                scan_enabled: bool = True) -> ThreadingHTTPServer:
    if project_scope is None and scan_scope is not None:
        project_scope = scan_scope.projects
    handler = type(
        "BoundReviewHandler",
        (ReviewHandler,),
        {
            "cfg": cfg,
            "scan_scope": scan_scope,
            "project_scope": project_scope,
            "scan_enabled": bool(scan_enabled),
        },
    )
    server = ThreadingHTTPServer((cfg.review_host, cfg.review_port), handler)
    server.daemon_threads = True
    return server
