import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

from helpers import make_cfg, write_png

from app import db, sku_groups, stage_jobs
from app.review import make_server
from app.confirm_publish import copy_final_to_confirm, resolve_task_final
from app.roles import TOP


class SkuWorkbenchTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.cfg = make_cfg(self.base, layout="project_date")
        self.root = self.cfg.root
        self.sku_dir = self.root / "项目A" / "12月14日" / "货号1"
        self.model = self.sku_dir / "模特图" / "1.png"
        write_png(self.model)
        self.success = self.sku_dir / "AI成品" / "成功对比图" / "1_AI.png"
        write_png(self.success, 80, 120, (10, 20, 30))
        self.confirm = self.sku_dir / "AI成品" / "确认图" / "1_AI.png"
        db.init_db(self.cfg)
        self.conn = db.connect(self.cfg)
        self.task = db.insert_task(
            self.conn, task_key="sku-1", project="项目A", sku="货号1",
            model_path=str(self.model), model_hash="m",
            face_path=None, face_hash=None,
            clothing_paths=[str(self.model)], clothing_hashes=["c"],
            task_type=TOP,
        )
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.td.cleanup()

    def test_group_date_and_final_fallback(self):
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (self.task["id"],),
        ).fetchone()
        self.assertEqual(sku_groups.derive_date(self.cfg, task), "12月14日")
        self.assertEqual(resolve_task_final(self.cfg, task), self.success)
        groups = sku_groups.aggregate_groups(self.cfg, self.conn)
        self.assertEqual(groups["summary"]["total"], 1)
        group = groups["groups"][0]
        self.assertEqual(group["sku"], "货号1")
        self.assertEqual(group["date"], "12月14日")

    def test_copy_final_to_confirm_is_idempotent_and_archives(self):
        task = self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (self.task["id"],),
        ).fetchone()
        first = copy_final_to_confirm(self.cfg, task, self.success)
        self.assertTrue(first["copied"])
        self.assertTrue(self.confirm.is_file())
        second = copy_final_to_confirm(self.cfg, task, self.success)
        self.assertFalse(second["copied"])
        other = self.sku_dir / "AI成品" / "成功对比图" / "1_AI.png"
        write_png(other, 80, 120, (200, 0, 0))
        third = copy_final_to_confirm(self.cfg, task, other)
        self.assertTrue(third["copied"])
        self.assertTrue(third["archived"])
        self.assertEqual(self.confirm.read_bytes(), other.read_bytes())

    def test_complete_group_after_confirm_and_post_artifacts(self):
        self.confirm.parent.mkdir(parents=True, exist_ok=True)
        write_png(self.confirm, 80, 120, (10, 20, 30))
        for ratio in ("1比1", "3比4", "9比16"):
            write_png(self.sku_dir / "AI成品" / "确认图" / ratio / "1_AI.jpg")
        detail = self.sku_dir / "AI成品" / "确认图" / "详情页"
        write_png(detail / "货号1_详情页.jpg")
        (detail / "货号1_详情页.psd").write_bytes(b"psd")
        for i in range(1, 16):
            write_png(detail / "切片" / f"{i}.jpg")
        self.conn.execute("UPDATE tasks SET status='DONE' WHERE id=?", (self.task["id"],))
        self.conn.commit()
        group = sku_groups.aggregate_groups(self.cfg, self.conn)["groups"][0]
        self.assertEqual(group["stage"], "complete")
        self.assertTrue(group["complete"])

    def test_approve_api_copies_confirm(self):
        self.conn.execute(
            "UPDATE tasks SET status='NEEDS_REVIEW', final_path=? WHERE id=?",
            (str(self.success), self.task["id"]),
        )
        self.conn.commit()
        server = make_server(self.cfg)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/tasks/{self.task['id']}/decision",
                data=json.dumps({"action": "approve"}).encode(),
                headers={
                    "Content-Type": "application/json",
                    "X-Review-Token": self.cfg.review_token,
                },
                method="POST",
            )
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 200)
        finally:
            server.shutdown()
            server.server_close()
        row = self.conn.execute(
            "SELECT status FROM tasks WHERE id=?", (self.task["id"],),
        ).fetchone()
        self.assertEqual(row["status"], "DONE")
        self.assertTrue(self.confirm.is_file())

    def test_detail_final_url_changes_with_file_mtime(self):
        self.conn.execute(
            "UPDATE tasks SET status='NEEDS_REVIEW', final_path=? WHERE id=?",
            (str(self.success), self.task["id"]),
        )
        self.conn.commit()
        gid = sku_groups.encode_group_id("项目A", "12月14日", "货号1")
        server = make_server(self.cfg)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            def detail():
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/skus/{gid}?refresh=1",
                    headers={"X-Review-Token": self.cfg.review_token},
                )
                with urllib.request.urlopen(req) as resp:
                    return json.load(resp)

            first = detail()["tasks"][0]["images"]["final"]
            self.assertIn("&v=", first)
            self.success.touch()
            second = detail()["tasks"][0]["images"]["final"]
            self.assertNotEqual(first, second)
        finally:
            server.shutdown()
            server.server_close()

    def test_stage_job_has_single_running_lock(self):
        job = stage_jobs.create_job(
            self.cfg, self.conn, group_key="g", project="项目A",
            date="12月14日", sku="货号1", stage="ratios", force=False,
        )
        self.assertEqual(job["status"], "RUNNING")
        with self.assertRaises(RuntimeError):
            stage_jobs.create_job(
                self.cfg, self.conn, group_key="g", project="项目A",
                date="12月14日", sku="货号1", stage="detail", force=False,
            )
        self.conn.execute("UPDATE sku_jobs SET status='SUCCEEDED' WHERE id=?", (job["id"],))
        self.conn.commit()

    def test_stage_command_uses_repo_root_and_stage(self):
        cmd = stage_jobs._cmd(self.sku_dir, "货号1", "ratios", "项目A", True)
        self.assertIn("confirm_workflow.py", cmd[1])
        self.assertIn("--source", cmd)
        self.assertIn(str(self.sku_dir.parent), cmd)
        self.assertIn("--force", cmd)


if __name__ == "__main__":
    unittest.main()
