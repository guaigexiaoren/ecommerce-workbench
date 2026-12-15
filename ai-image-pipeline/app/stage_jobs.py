"""后段阶段任务：用子进程调用 confirm_workflow，并记录锁/日志/状态。"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from . import db
from .config import PROJECT_ROOT, Config
from .util import now_iso

STAGES = ("ratios", "detail", "slice", "finish")
TIMEOUTS = {"ratios": 1800, "detail": 3600, "slice": 600, "finish": 6300}
RUNNING = "RUNNING"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"
TIMEOUT = "TIMEOUT"


def _row(conn, job_id):
    return conn.execute("SELECT * FROM sku_jobs WHERE id=?", (job_id,)).fetchone()


def _update(conn, job_id, **fields):
    if not fields:
        return
    cols = ", ".join(f"{key}=?" for key in fields)
    conn.execute(
        f"UPDATE sku_jobs SET {cols} WHERE id=?",
        (*fields.values(), job_id),
    )
    conn.commit()


def current_running(conn):
    return conn.execute(
        "SELECT * FROM sku_jobs WHERE status=? ORDER BY id DESC LIMIT 1",
        (RUNNING,),
    ).fetchone()


def create_job(cfg: Config, conn, *, group_key: str, project: str, date: str,
               sku: str, stage: str, force: bool, actor: str = "web") -> dict:
    if stage not in STAGES:
        raise ValueError(f"未知阶段: {stage}")
    if current_running(conn):
        raise RuntimeError("已有后段任务在运行")
    try:
        cur = conn.execute(
            """INSERT INTO sku_jobs(
                   group_key, project, date, sku, stage, status,
                   lock_key, force, actor, created_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (group_key, project, date, sku, stage, RUNNING,
             "confirm_workflow", int(bool(force)), actor, now_iso()),
        )
        conn.commit()
    except Exception as exc:  # sqlite3.IntegrityError 也走这里
        conn.rollback()
        raise RuntimeError(f"创建后段任务失败: {exc}") from exc
    return dict(_row(conn, cur.lastrowid))


def _log_path(cfg: Config, group_key: str, job_id: int, stage: str) -> Path:
    directory = cfg.run_dir / "stage_jobs" / group_key
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{job_id}_{stage}.log"


def _cmd(sku_dir: Path, sku: str, stage: str, project: str, force: bool) -> list[str]:
    cmd = [
        sys.executable,
        str(PROJECT_ROOT / "scripts" / "confirm_workflow.py"),
        "--source", str(sku_dir.parent),
        "--skus", sku,
        "--stage", stage,
        "--project", project,
    ]
    if force:
        cmd.append("--force")
    return cmd


def _run(cfg: Config, job_id: int, sku_dir: Path, sku: str, stage: str,
         project: str, force: bool, log_path: Path) -> None:
    conn = db.connect(cfg)
    proc = None
    started = time.time()
    try:
        with log_path.open("ab") as log:
            log.write(("$ " + " ".join(_cmd(sku_dir, sku, stage, project, force)) + "\n").encode())
            log.flush()
            proc = subprocess.Popen(
                _cmd(sku_dir, sku, stage, project, force),
                cwd=str(PROJECT_ROOT),
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                env={**os.environ, "PYTHONUNBUFFERED": "1"},
            )
            _update(conn, job_id, pid=proc.pid, started_at=now_iso())
            try:
                code = proc.wait(timeout=TIMEOUTS[stage])
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                code = -1
                _update(conn, job_id, status=TIMEOUT, exit_code=code,
                        finished_at=now_iso(), error=f"超时 {TIMEOUTS[stage]} 秒")
                return
            status = SUCCEEDED if code == 0 else FAILED
            _update(conn, job_id, status=status, exit_code=code,
                    finished_at=now_iso(),
                    error="" if code == 0 else f"退出码 {code}",
                    result_json=json.dumps({"elapsed": round(time.time() - started, 1)}))
    except Exception as exc:  # noqa: BLE001
        _update(conn, job_id, status=FAILED, finished_at=now_iso(), error=str(exc)[:500])
    finally:
        conn.close()


def start_job(cfg: Config, job: dict, sku_dir: Path, sku: str, stage: str,
              project: str, force: bool) -> Path:
    log_path = _log_path(cfg, job["group_key"], job["id"], stage)
    conn = db.connect(cfg)
    try:
        _update(conn, job["id"], log_path=str(log_path))
    finally:
        conn.close()
    thread = threading.Thread(
        target=_run,
        args=(cfg, job["id"], sku_dir, sku, stage, project, force, log_path),
        daemon=True,
        name=f"sku-job-{job['id']}",
    )
    thread.start()
    return log_path


def _pid_alive(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def reap_stale_jobs(cfg: Config) -> int:
    conn = db.connect(cfg)
    changed = 0
    try:
        for row in conn.execute(
            "SELECT * FROM sku_jobs WHERE status=?", (RUNNING,)
        ).fetchall():
            stage = row["stage"]
            started = row["started_at"] or row["created_at"]
            too_old = False
            try:
                stamp = datetime.fromisoformat(started.replace("Z", "+00:00"))
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=timezone.utc)
                too_old = (time.time() - stamp.timestamp()) > TIMEOUTS.get(stage, 3600) + 300
            except (TypeError, ValueError):
                too_old = True
            if too_old or not _pid_alive(row["pid"]):
                _update(conn, row["id"], status=TIMEOUT if too_old else FAILED,
                        finished_at=now_iso(),
                        error="服务重启或进程已退出，任务被回收")
                changed += 1
    finally:
        conn.close()
    return changed


def shutdown_all(cfg: Config) -> None:
    conn = db.connect(cfg)
    try:
        pids = [
            row["pid"] for row in conn.execute(
                "SELECT pid FROM sku_jobs WHERE status=? AND pid IS NOT NULL",
                (RUNNING,),
            )
        ]
        for pid in pids:
            try:
                os.killpg(pid, signal.SIGTERM)
            except OSError:
                pass
        for row in conn.execute(
            "SELECT id FROM sku_jobs WHERE status=?", (RUNNING,)
        ).fetchall():
            _update(conn, row["id"], status=FAILED, finished_at=now_iso(),
                    error="审核台退出，任务被终止")
    finally:
        conn.close()


def log_tail(job_row, max_bytes: int = 65536) -> tuple[bytes, bool]:
    raw = job_row["log_path"] if "log_path" in job_row.keys() else None
    if not raw:
        return b"", False
    path = Path(raw)
    if not path.is_file():
        return b"", False
    size = path.stat().st_size
    with path.open("rb") as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
            return fh.read(), True
        return fh.read(), False
