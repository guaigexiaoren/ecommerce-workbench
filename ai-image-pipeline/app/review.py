"""局域网审核台：列表、详情、图片流、人工决策。"""
from __future__ import annotations

import hmac
import json
import logging
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlencode, urlparse

from . import db, deliver, sku_groups, stage_jobs
from .config import Config
from .confirm_publish import (
    copy_final_to_confirm, resolve_task_final, restore_confirm, sync_group_confirm,
)
from .deliver import deliver_task
from .models import (
    ABANDONED, DONE, GENERATE_RUNNING, NEEDS_REVIEW, PENDING, PROMPT_RUNNING,
    QC_RUNNING, REDO_QUEUED, UNKNOWN_BILLING, transition,
)
from .pipeline import publish
from .prompts import append_feedback
from .util import is_image, mime_for_path, now_iso, prepare_image

log = logging.getLogger(__name__)

_GROUP_CACHE: dict = {}
_CACHE_TTL = {"list": 5.0, "detail": 3.0}


def _cache_get(cfg: Config, kind: str, key: str):
    item = _GROUP_CACHE.get((str(cfg.db_path), kind, key))
    if item and time.monotonic() - item[0] < _CACHE_TTL[kind]:
        return item[1]
    return None


def _cache_set(cfg: Config, kind: str, key: str, value) -> None:
    _GROUP_CACHE[(str(cfg.db_path), kind, key)] = (time.monotonic(), value)


def _cache_clear(cfg: Config) -> None:
    prefix = str(cfg.db_path)
    for key in [k for k in _GROUP_CACHE if k[0] == prefix]:
        _GROUP_CACHE.pop(key, None)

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

    # ---------- 基础 ----------
    def log_message(self, fmt, *args):
        log.debug("review %s - %s", self.address_string(), fmt % args)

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
        if need_header:
            supplied = self.headers.get("X-Review-Token") or self._cookie("review_csrf")
            return bool(supplied) and hmac.compare_digest(supplied, token)
        query_token = parse_qs(urlparse(self.path).query).get("token", [None])[0]
        supplied = query_token or self._cookie("review_auth") or self.headers.get("X-Review-Token")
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
            self.send_header("Set-Cookie", f"review_auth={token}; Path=/; HttpOnly; SameSite=Strict")
            self.send_header("Set-Cookie", f"review_csrf={token}; Path=/; SameSite=Strict")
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
        if path == "/api/skus":
            return self._api_sku_list(parsed.query)
        if path.startswith("/api/skus/"):
            if path.endswith("/log"):
                return self._api_sku_job_log(path)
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
        if project:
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
        conn = db.connect(self.cfg)
        try:
            counts = {
                r["status"]: r["n"]
                for r in conn.execute("SELECT status, COUNT(*) AS n FROM tasks GROUP BY status")
            }
            alerts = [dict(r) for r in db.open_alerts(conn)]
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
        finally:
            conn.close()
        return self._json(200, {
            "counts": counts,
            "alerts": alerts,
            "paid_calls_today": paid,
            "unknown_calls": unknown,
            "projects": projects,
        })

    def _api_task_detail(self, path: str):
        try:
            task_id = int(path.strip("/").split("/")[2])
        except (IndexError, ValueError):
            return self._send(400, b"bad task id")
        conn = db.connect(self.cfg)
        try:
            row = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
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

    def _image_response(self, target: Path):
        width = self._query_width()
        if width:
            try:
                data, mime = prepare_image(
                    target, self.cfg.cache_dir / "review_thumbs" / str(width),
                    max_edge=width,
                )
                return self._send(200, data, mime,
                                  cache_control="private, max-age=300")
            except Exception:  # noqa: BLE001 - 缩略图失败退回原图
                pass
        self._send(200, target.read_bytes(), mime_for_path(target))

    def _group_thumb_url(self, group: dict, thumb: dict) -> str:
        gid = group["group_id"]
        if thumb.get("kind") == "model":
            return f"/img/{thumb['task_id']}/model?w=240"
        return f"/img/sku/{gid}/{thumb['kind']}/{quote(str(thumb.get('name') or ''), safe='')}?w=240"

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
        cache_key = urlencode(sorted(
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
        conn = db.connect(self.cfg)
        try:
            data = sku_groups.aggregate_groups(
                self.cfg, conn,
                status=qs.get("status", ["all"])[0],
                project=qs.get("project", [""])[0].strip(),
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
        group = self._attach_group_urls(group)
        gid = group["group_id"]
        for task in group.get("tasks", []):
            task["status_label"] = STATUS_LABELS.get(task["status"], task["status"])
            task["images"] = {
                "model": f"/img/{task['id']}/model?w=900",
                "final": (
                    f"/img/{task['id']}/final?w=900"
                    if task.get("final") else None
                ),
            }
            task["has_final"] = bool(task.get("final"))
            task.pop("model_path", None)
            task.pop("final", None)
        artifacts = group.get("artifacts", {})
        for key in ("confirm", "success", "review", "second"):
            artifacts[key] = [
                {
                    "name": name,
                    "url": f"/img/sku/{gid}/{key}/{quote(name, safe='')}?w=1200",
                }
                for name in artifacts.get(key, [])
            ]
        artifacts["ratios"] = {
            ratio: [
                {
                    "name": name,
                    "url": f"/img/sku/{gid}/confirm/ratio/{quote(ratio, safe='')}/"
                           f"{quote(name, safe='')}?w=300",
                }
                for name in names
            ]
            for ratio, names in artifacts.get("ratios", {}).items()
        }
        detail = artifacts.get("detail", {})
        artifacts["detail"] = {
            **detail,
            "jpg_url": (
                f"/img/sku/{gid}/confirm/detail/{quote(detail['jpg'], safe='')}?w=1200"
                if detail.get("jpg") else None
            ),
        }
        artifacts["slices"] = [
            {
                "n": int(Path(name).stem),
                "url": f"/img/sku/{gid}/confirm/slice/{quote(name, safe='')}?w=300",
            }
            for name in artifacts.get("slices", [])
            if Path(name).stem.isdigit()
        ]
        for job in group.get("jobs", []):
            job["log_url"] = f"/api/skus/{gid}/jobs/{job['id']}/log"
        _cache_set(self.cfg, "detail", token, group)
        return self._json(200, group)

    def _api_sku_job_log(self, path: str):
        parts = path.strip("/").split("/")
        if len(parts) < 6:
            return self._send(404, b"not found")
        gid, job_id = parts[2], parts[4]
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
        if not job:
            return self._send(404, b"not found")
        data, truncated = stage_jobs.log_tail(job)
        self._send(
            200, data, "text/plain; charset=utf-8",
            extra_headers={
                "X-Job-Status": job["status"],
                "X-Log-Truncated": "true" if truncated else "false",
            },
        )

    def _serve_sku_image(self, path: str):
        parts = path.strip("/").split("/")
        if len(parts) < 5:
            return self._send(404, b"bad image path")
        gid = parts[2]
        identity = sku_groups.decode_group_id(gid)
        if not identity:
            return self._send(400, b"bad group id")
        project, date, sku = identity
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
        if not task:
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
            target = task["final_path"]
            if not target or not Path(target).is_file():
                fallback = resolve_task_final(self.cfg, task)
                target = str(fallback) if fallback else target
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
        if path.startswith("/api/tasks/") and path.endswith("/decision"):
            return self._api_decision(path)
        if path.startswith("/api/skus/") and path.endswith("/stage"):
            return self._api_sku_stage(path)
        if path.startswith("/api/skus/") and path.endswith("/sync-confirm"):
            return self._api_sku_sync_confirm(path)
        return self._send(404, b"not found")

    def _sku_rows(self, token: str):
        identity = sku_groups.decode_group_id(token)
        if not identity:
            return None, None
        project, date, sku = identity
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
        if stage in ("ratios", "detail") and not arts["confirmed"]:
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

    def _api_decision(self, path: str):
        try:
            task_id = int(path.strip("/").split("/")[2])
        except (IndexError, ValueError):
            return self._send(400, b"bad task id")
        payload = self._read_json()
        action = str(payload.get("action", ""))
        note = payload.get("note") or None
        from_stage = str(payload.get("from_stage") or "")

        conn = db.connect(self.cfg)
        try:
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not task:
                return self._send(404, b"not found")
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

            elif action in ("redo", "redo_with_note"):
                if status not in (NEEDS_REVIEW, UNKNOWN_BILLING):
                    return self._json(409, {"error": f"当前状态 {status} 不能重做"})
                resume = from_stage if from_stage in ("prompt", "generate") else "generate"
                fields = {
                    "attempt": 0,
                    "resume_stage": resume,
                    "review_note": note,
                    "last_error": None,
                    "published_path": None,
                    "next_run_at": now_iso(),
                }
                if action == "redo_with_note" and note and resume == "generate":
                    prompts = json.loads(task["prompt_json"]) if task["prompt_json"] else {}
                    qc = json.loads(task["qc_json"]) if task["qc_json"] else None
                    updated = append_feedback(prompts, qc, note=note, stage="one_shot")
                    fields["prompt_json"] = json.dumps(updated, ensure_ascii=False)
                to_status = REDO_QUEUED

            elif action == "abandon":
                if status in (DONE, ABANDONED):
                    return self._json(409, {"error": "任务已结束"})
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


def make_server(cfg: Config) -> ThreadingHTTPServer:
    handler = type("BoundReviewHandler", (ReviewHandler,), {"cfg": cfg})
    server = ThreadingHTTPServer((cfg.review_host, cfg.review_port), handler)
    server.daemon_threads = True
    return server
