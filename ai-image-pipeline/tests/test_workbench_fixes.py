from __future__ import annotations

import io
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from helpers import make_cfg, write_png

from app import db, sku_groups
from app.__main__ import cmd_serve, cmd_task
from app.confirm_order import (
    needs_detail_rebuild,
    order_path,
    ordered_confirmed_images,
    write_order_keys,
)
from app.confirm_publish import resolve_task_nas_final
from app.deliver import deliver_task
from app.models import NEEDS_REVIEW, REDO_QUEUED
from app.review import make_server
from app.roles import TOP
from app.scanner import scan_once, scope_from_options
from app.sku_groups import _complete
from test_deliver import make_deliver_task
from test_new_layout import build_new_tree


def _call(port: int, path: str, method: str = "GET", payload=None,
          token: str = "test-token"):
    headers = {"Content-Type": "application/json", "X-Review-Token": token}
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method,
    )
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read()
            ctype = resp.headers.get("Content-Type", "")
            body = json.loads(raw) if "json" in ctype else raw
            return resp.status, body
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw)
        except ValueError:
            body = raw.decode("utf-8", "replace")
        return exc.code, body


class ConfirmOrderLogicTest(unittest.TestCase):
    def _sku(self, base: Path) -> Path:
        sku = base / "货号1"
        confirm = sku / "AI成品" / "确认图"
        confirm.mkdir(parents=True)
        return sku

    def test_natural_variant_and_custom_order(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sku = self._sku(base)
            confirm = sku / "AI成品" / "确认图"
            for name in ("10_AI.png", "2_AI.png", "1_AI.png",
                         "1_AI_已处理_去水印.png"):
                write_png(confirm / name, 20, 20)
            ordered = ordered_confirmed_images(sku)
            self.assertEqual(
                [p.name for p in ordered],
                ["1_AI_已处理_去水印.png", "2_AI.png", "10_AI.png"],
            )
            write_order_keys(sku, ["10", "2", "1"])
            self.assertEqual(
                [p.name for p in ordered_confirmed_images(sku)],
                ["10_AI.png", "2_AI.png", "1_AI_已处理_去水印.png"],
            )
            write_png(confirm / "3_AI.png", 20, 20)
            self.assertEqual(
                [p.name for p in ordered_confirmed_images(sku)],
                ["10_AI.png", "2_AI.png", "1_AI_已处理_去水印.png", "3_AI.png"],
            )
            (confirm / "2_AI.png").unlink()
            write_png(confirm / "2_AI_已处理_换人脸.png", 20, 20)
            self.assertEqual(
                [p.name for p in ordered_confirmed_images(sku)],
                ["10_AI.png", "2_AI_已处理_换人脸.png",
                 "1_AI_已处理_去水印.png", "3_AI.png"],
            )
            order_path(sku).write_text("{bad json", encoding="utf-8")
            self.assertEqual(
                [p.name for p in ordered_confirmed_images(sku)],
                ["1_AI_已处理_去水印.png", "2_AI_已处理_换人脸.png",
                 "3_AI.png", "10_AI.png"],
            )
            detail = sku / "AI成品" / "确认图" / "详情页" / "货号1_详情页.jpg"
            write_png(detail, 20, 20)
            os.utime(detail, (1_000_000_000, 1_000_000_000))
            os.utime(order_path(sku), (900_000_000, 900_000_000))
            self.assertFalse(needs_detail_rebuild(sku, detail))
            write_order_keys(sku, ["3", "2", "1", "10"])
            os.utime(order_path(sku), (1_000_000_100, 1_000_000_100))
            self.assertTrue(needs_detail_rebuild(sku, detail))

    def test_order_change_marks_detail_stale_and_blocks_complete(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sku = self._sku(base) / "AI成品" / "确认图"
            confirm = Path(td) / "货号1" / "AI成品" / "确认图"
            write_png(confirm / "1_AI.png", 20, 20)
            for ratio in sku_groups.RATIOS:
                write_png(confirm / ratio / "1_AI.jpg", 20, 20)
            detail = confirm / "详情页"
            write_png(detail / "货号1_详情页.jpg", 20, 20)
            (detail / "货号1_详情页.psd").write_bytes(b"psd")
            for i in range(1, 16):
                write_png(detail / "切片" / f"{i}.jpg", 20, 20)
            write_order_keys(Path(td) / "货号1", ["1"])
            old = 1_000_000_000
            os.utime(detail / "货号1_详情页.jpg", (old, old))
            os.utime(order_path(Path(td) / "货号1"), (old + 100, old + 100))
            arts = sku_groups.scan_artifacts(Path(td) / "货号1")
            self.assertTrue(arts["detail_old"])
            self.assertFalse(arts["ratio_old"]["1比1"])
            post = sku_groups._post_summary(arts)
            tasks = [{"status": "DONE", "model_path": str(Path(td) / "货号1" / "模特图" / "1.png")}]
            self.assertFalse(_complete(tasks, arts, post))

    def test_confirm_priority_over_newer_review(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            sku = base / "画面" / "模特图" / "1.png"
            model = sku
            write_png(model, 20, 20)
            sku_dir = model.parent.parent
            confirm_dir = sku_dir / "AI成品" / "确认图"
            success_dir = sku_dir / "AI成品" / "成功对比图"
            review_dir = sku_dir / "AI成品" / "人工审核"
            for d in (confirm_dir, success_dir, review_dir):
                d.mkdir(parents=True, exist_ok=True)
            confirm = confirm_dir / "1_AI.jpg"
            success = success_dir / "1_AI.jpg"
            review = review_dir / "1_AI.jpg"
            write_png(confirm, 20, 20, (1, 2, 3))
            write_png(success, 20, 20, (4, 5, 6))
            write_png(review, 20, 20, (7, 8, 9))
            os.utime(confirm, (1_000_000_000, 1_000_000_000))
            os.utime(success, (1_000_000_100, 1_000_000_100))
            os.utime(review, (1_000_000_200, 1_000_000_200))
            task = {
                "id": 1,
                "model_path": str(model), "project": "项目A", "sku": "货号1",
                "task_key": "k",
            }
            self.assertEqual(resolve_task_nas_final(task), confirm)
            finals = sku_groups._finals_from_artifacts(
                [task],
                {"confirmed": [confirm], "success": [success], "review": [review]},
            )
            self.assertEqual(finals[1], confirm)


class ReviewWorkbenchFixesTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.cfg = make_cfg(
            self.base,
            layout="project_date",
            nas_unc_root="\\\\10.6.6.6\\ai作图\\内部项目\\AI 项目",
        )
        self.sku_dir = self.cfg.root / "项目A" / "12月14日" / "货号1"
        self.model = self.sku_dir / "模特图" / "1.png"
        write_png(self.model)
        db.init_db(self.cfg)
        self.conn = db.connect(self.cfg)
        self.task = db.insert_task(
            self.conn, task_key="fix-1", project="项目A", sku="货号1",
            model_path=str(self.model), model_hash="m",
            face_path=None, face_hash=None,
            clothing_paths=[str(self.model)], clothing_hashes=["c"],
            task_type=TOP,
        )
        self.conn.commit()
        self.gid = sku_groups.encode_group_id("项目A", "12月14日", "货号1")
        self.server = make_server(self.cfg)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]
        self.confirm_dir = self.sku_dir / "AI成品" / "确认图"

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.conn.close()
        self.td.cleanup()

    def _confirm(self, *keys):
        for key in keys:
            write_png(self.confirm_dir / f"{key}_AI.png", 20, 20)

    def test_confirm_order_api_validation_and_persistence(self):
        self._confirm("1", "2", "3")
        status, detail = _call(self.port, f"/api/skus/{self.gid}?refresh=1")
        self.assertEqual(status, 200)
        items = detail["artifacts"]["confirm"]
        self.assertEqual([item["key"] for item in items], ["1", "2", "3"])
        self.assertTrue(all("?w=1200&v=" in item["url"] for item in items))

        status, body = _call(
            self.port, f"/api/skus/{self.gid}/confirm-order", "POST",
            {"keys": ["2", "1", "3"]},
        )
        self.assertEqual(status, 200, body)
        self.assertTrue(body["changed"])
        self.assertTrue((self.confirm_dir / ".confirm_order.json").is_file())
        status, detail = _call(self.port, f"/api/skus/{self.gid}?refresh=1")
        self.assertEqual(
            [item["key"] for item in detail["artifacts"]["confirm"]],
            ["2", "1", "3"],
        )
        status, body = _call(
            self.port, f"/api/skus/{self.gid}/confirm-order", "POST",
            {"keys": ["2", "1", "3"]},
        )
        self.assertEqual(status, 200)
        self.assertFalse(body["changed"])
        status, _ = _call(
            self.port, f"/api/skus/{self.gid}/confirm-order", "POST",
            {"keys": ["1", "1", "2"]},
        )
        self.assertEqual(status, 400)
        status, _ = _call(
            self.port, f"/api/skus/{self.gid}/confirm-order", "POST",
            {"keys": ["1", "2"]},
        )
        self.assertEqual(status, 409)
        self.conn.execute(
            "INSERT INTO sku_jobs(group_key,project,date,sku,stage,status,created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (self.gid, "项目A", "12月14日", "货号1", "finish", "RUNNING", "2026-01-01T00:00:00Z"),
        )
        self.conn.commit()
        status, _ = _call(
            self.port, f"/api/skus/{self.gid}/confirm-order", "POST",
            {"keys": ["1", "2", "3"]},
        )
        self.assertEqual(status, 409)

    def test_confirmed_historical_is_locked(self):
        self._confirm("1")
        self.conn.execute(
            "UPDATE tasks SET status='NEEDS_REVIEW' WHERE id=?", (self.task["id"],),
        )
        self.conn.commit()
        status, detail = _call(self.port, f"/api/skus/{self.gid}?refresh=1")
        self.assertEqual(status, 200)
        row = detail["tasks"][0]
        self.assertTrue(row["confirmed_locked"])
        self.assertEqual(row["stage"], "confirmed_historical")
        status, task = _call(self.port, f"/api/tasks/{self.task['id']}")
        self.assertEqual(status, 200)
        self.assertTrue(task["confirmed_locked"])
        status, _ = _call(
            self.port, f"/api/tasks/{self.task['id']}/decision", "POST",
            {"action": "redo", "from_stage": "generate"},
        )
        self.assertEqual(status, 409)
        status, _ = _call(
            self.port, f"/api/tasks/{self.task['id']}/decision", "POST",
            {"action": "abandon"},
        )
        self.assertEqual(status, 409)
        row = self.conn.execute(
            "SELECT status FROM tasks WHERE id=?", (self.task["id"],),
        ).fetchone()
        self.assertEqual(row["status"], "NEEDS_REVIEW")

    def test_finish_status_reports_progress_marker(self):
        self._confirm("1")
        with patch("app.stage_jobs.start_job", return_value=Path("/tmp/x.log")):
            status, data = _call(
                self.port, f"/api/skus/{self.gid}/stage", "POST",
                {"stage": "finish", "force": True},
            )
        self.assertEqual(status, 202)
        log = self.base / "job.log"
        log.write_text("$ cmd\n[finish] ratios\n[finish] detail\n", encoding="utf-8")
        self.conn.execute(
            "UPDATE sku_jobs SET log_path=? WHERE id=?",
            (str(log), data["job_id"]),
        )
        self.conn.commit()
        status, st = _call(self.port, data["status_url"])
        self.assertEqual(status, 200)
        self.assertEqual(st["progress_stage"], "detail")
        self.assertIn("log_url", st)


class CliTaskActionsTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.cfg = make_cfg(self.base, layout="project_date")
        db.init_db(self.cfg)
        self.sku_dir = self.cfg.root / "项目A" / "12月14日" / "货号1"
        self.model = self.sku_dir / "模特图" / "1.png"
        self.final = self.cfg.artifacts_dir / "1" / "final.jpg"
        write_png(self.model)
        write_png(self.final)
        conn = db.connect(self.cfg)
        try:
            row = db.insert_task(
                conn, task_key="cli-1", project="项目A", sku="货号1",
                model_path=str(self.model), model_hash="m",
                face_path=None, face_hash=None,
                clothing_paths=[str(self.model)], clothing_hashes=["c"],
                task_type=TOP,
            )
            self.task_id = row["id"]
            conn.execute(
                "UPDATE tasks SET status='NEEDS_REVIEW', final_path=?, "
                "prompt_json='{\"one_shot_prompt\":\"base\"}' WHERE id=?",
                (str(self.final), self.task_id),
            )
            conn.commit()
        finally:
            conn.close()

    def tearDown(self):
        self.td.cleanup()

    def _args(self, action, note=None):
        return SimpleNamespace(action=action, id=self.task_id, note=note,
                               from_stage="generate")

    def test_cli_retry_uses_shared_quota_decisions_and_second_edit(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cmd_task(self.cfg, self._args("retry")), 0)
        conn = db.connect(self.cfg)
        try:
            row = conn.execute(
                "SELECT status FROM tasks WHERE id=?", (self.task_id,),
            ).fetchone()
            self.assertEqual(row["status"], REDO_QUEUED)
            decisions = conn.execute(
                "SELECT action, actor FROM decisions WHERE task_id=? ORDER BY id",
                (self.task_id,),
            ).fetchall()
            self.assertEqual([(d["action"], d["actor"]) for d in decisions],
                             [("redo", "cli")])
            conn.execute(
                "UPDATE tasks SET status='NEEDS_REVIEW' WHERE id=?", (self.task_id,),
            )
            conn.commit()
        finally:
            conn.close()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cmd_task(self.cfg, self._args("retry")), 1)
        self.assertIn("1/1", out.getvalue())

        conn = db.connect(self.cfg)
        try:
            conn.execute(
                "UPDATE tasks SET status='NEEDS_REVIEW' WHERE id=?", (self.task_id,),
            )
            conn.commit()
        finally:
            conn.close()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(
                cmd_task(self.cfg, self._args("retry", note="去水印")), 0,
            )
        conn = db.connect(self.cfg)
        try:
            row = conn.execute(
                "SELECT status, resume_stage FROM tasks WHERE id=?", (self.task_id,),
            ).fetchone()
            self.assertEqual(row["status"], REDO_QUEUED)
            self.assertEqual(row["resume_stage"], "second")
            decisions = conn.execute(
                "SELECT action, actor, note FROM decisions WHERE task_id=? ORDER BY id",
                (self.task_id,),
            ).fetchall()
            self.assertEqual(decisions[-1]["action"], "redo_with_note")
            self.assertEqual(decisions[-1]["actor"], "cli")
            self.assertEqual(decisions[-1]["note"], "去水印")
        finally:
            conn.close()

    def test_cli_retry_and_abandon_lock_confirmed_historical(self):
        write_png(self.sku_dir / "AI成品" / "确认图" / "1_AI.png", 20, 20)
        conn = db.connect(self.cfg)
        try:
            conn.execute(
                "UPDATE tasks SET status='NEEDS_REVIEW' WHERE id=?", (self.task_id,),
            )
            conn.commit()
        finally:
            conn.close()
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cmd_task(self.cfg, self._args("retry")), 1)
            self.assertEqual(cmd_task(self.cfg, self._args("abandon")), 1)
        self.assertIn("已确认", out.getvalue())


class ScanExistingSkuTest(unittest.TestCase):
    def test_preview_and_create_missing_model_task_for_existing_sku(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_new_tree(root)
            cfg = make_cfg(
                base, root,
                layout="project_date",
                fixed_library=str(root / "固定资料库"),
                min_face_images=1,
            )
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                first = scan_once(cfg, conn, projects=["项目A"])
                self.assertEqual(first["created"], 1)
            finally:
                conn.close()
            sku_dir = root / "项目A" / "12.8" / "货号1"
            write_png(sku_dir / "模特图" / "02.png", 64, 64, (100, 110, 120))
            server = make_server(cfg, scan_scope=scope_from_options({"scan_projects": ["项目A"]}))
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                port = server.server_address[1]
                status, data = _call(port, "/api/scan/preview")
                self.assertEqual(status, 200)
                row = next(r for r in data["ready"] if r["sku"] == "货号1")
                self.assertEqual(row["existing_tasks"], 1)
                self.assertEqual(row["new_tasks"], 1)
                self.assertEqual(row["estimated_tasks"], 1)
                status, res = _call(port, "/api/scan", "POST", {"targets": [{
                    "project": "项目A", "date": "12.8", "sku": "货号1",
                }]})
                self.assertEqual(status, 200)
                self.assertEqual(res["created"], 1)
            finally:
                server.shutdown()
                server.server_close()
            conn = db.connect(cfg)
            try:
                n = conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]
                self.assertEqual(n, 2)
            finally:
                conn.close()


class DeliverCrossExtensionTest(unittest.TestCase):
    def test_cleanup_other_removes_old_extension_but_keeps_other_task(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = make_cfg(base)
            task = make_deliver_task(base, overall="pass", task_key="abcdef123456")
            ai_dir = Path(task["model_path"]).parent.parent / "AI成品"
            review = ai_dir / "人工审核"
            meta = (cfg.run_dir / "delivered" / "项目A" / TOP / "货号1" / "1.json")
            meta.parent.mkdir(parents=True, exist_ok=True)
            meta.write_text(json.dumps({"task_key": "oldkey123456"}), encoding="utf-8")
            protected = review / "1_AI.png"
            stale = review / "1_AI_abcdef.jpg"
            write_png(protected, 10, 10)
            write_png(stale, 10, 10)
            deliver_task(cfg, None, task, force=True)
            self.assertFalse(stale.exists())
            self.assertTrue(protected.exists())


class ServeTaskOnlyTest(unittest.TestCase):
    def test_task_ids_skip_scanner_and_disable_scan(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = make_cfg(base)
            db.init_db(cfg)
            captured = {}

            class FakeServer:
                def serve_forever(self):
                    return None

                def shutdown(self):
                    return None

                def server_close(self):
                    return None

            class FakePipeline:
                def __init__(self, *args, **kwargs):
                    pass

                def worker_loop(self):
                    return None

            def fake_make_server(cfg, scan_scope=None, scan_enabled=True, **kwargs):
                captured["scan_enabled"] = scan_enabled
                return FakeServer()

            with patch("app.__main__.make_server", side_effect=fake_make_server), \
                 patch("app.__main__.Pipeline", FakePipeline), \
                 patch("app.__main__.scanner_loop", side_effect=AssertionError("scan")), \
                 patch("app.__main__.time.sleep", side_effect=KeyboardInterrupt):
                self.assertEqual(cmd_serve(cfg, task_ids=[1]), 0)
            self.assertIs(captured.get("scan_enabled"), False)


if __name__ == "__main__":
    unittest.main()
