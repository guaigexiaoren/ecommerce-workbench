from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from helpers import make_cfg, write_png

from app import db, sku_groups, stage_jobs
from app.confirm_publish import nas_unc_path, resolve_task_nas_final
from app.review import make_server
from app.roles import TOP


def _request(port: int, path: str, method: str = "GET", payload=None,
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
            return resp.status, body, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        ctype = exc.headers.get("Content-Type", "")
        try:
            body = json.loads(raw) if "json" in ctype else raw
        except ValueError:
            body = raw.decode("utf-8", "replace")
        return exc.code, body, dict(exc.headers)


class WorkbenchV2Test(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.cfg = make_cfg(
            self.base,
            layout="project_date",
            nas_unc_root="\\\\10.6.6.6\\ai作图\\内部项目\\AI 项目",
        )
        self.root = self.cfg.root
        self.sku_dir = self.root / "项目A" / "12月14日" / "货号1"
        self.model = self.sku_dir / "模特图" / "1.png"
        write_png(self.model)
        db.init_db(self.cfg)
        self.conn = db.connect(self.cfg)
        self.task = db.insert_task(
            self.conn, task_key="v2-1", project="项目A", sku="货号1",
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

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.conn.close()
        self.td.cleanup()

    def _set_review(self, **fields):
        allowed = {
            "status": "NEEDS_REVIEW",
            "final_path": None,
            "prompt_json": "{}",
        }
        allowed.update(fields)
        sets = ", ".join(f"{key}=?" for key in allowed)
        self.conn.execute(
            f"UPDATE tasks SET {sets} WHERE id=?",
            (*allowed.values(), self.task["id"]),
        )
        self.conn.commit()

    def _post_decision(self, action, note=None):
        return _request(
            self.port, f"/api/tasks/{self.task['id']}/decision", "POST",
            {"action": action, "note": note, "from_stage": "generate"},
        )

    def test_nas_unc_path_conversion(self):
        confirm_dir = self.sku_dir / "AI成品" / "确认图"
        self.assertEqual(
            nas_unc_path(self.cfg, confirm_dir),
            "\\\\10.6.6.6\\ai作图\\内部项目\\AI 项目\\项目A\\12月14日\\货号1\\AI成品\\确认图",
        )
        outside = self.base / "外部" / "确认图"
        self.assertEqual(nas_unc_path(self.cfg, outside), "")
        cfg_no_unc = make_cfg(self.base / "case2", self.root, layout="project_date")
        self.assertEqual(nas_unc_path(cfg_no_unc, confirm_dir), "")

    def test_detail_uses_nas_final_and_versioned_urls(self):
        local_final = self.cfg.artifacts_dir / "1" / "final.jpg"
        write_png(local_final)
        self._set_review(final_path=str(local_final))
        status, data, _ = _request(self.port, f"/api/skus/{self.gid}?refresh=1")
        self.assertEqual(status, 200)
        self.assertEqual(
            data["nas_confirm_dir"],
            "\\\\10.6.6.6\\ai作图\\内部项目\\AI 项目\\项目A\\12月14日\\货号1\\AI成品\\确认图",
        )
        self.assertNotIn("sku_dir", data)
        task = data["tasks"][0]
        self.assertIsNone(task["images"]["final"])
        self.assertIn("&v=", task["images"]["model"])
        self.assertNotIn("&v=0", task["images"]["model"])
        status, _, _ = _request(self.port, f"/img/{self.task['id']}/final")
        self.assertEqual(status, 404)

        status, listed, _ = _request(self.port, "/api/skus?status=all&refresh=1")
        self.assertEqual(status, 200)
        thumb = listed["groups"][0]["thumb_urls"][0]
        self.assertIn("&v=", thumb)
        self.assertNotIn("&v=0", thumb)

        confirm = self.sku_dir / "AI成品" / "确认图" / "1_AI.png"
        write_png(confirm, 80, 120, (10, 20, 30))
        status, data, _ = _request(self.port, f"/api/skus/{self.gid}?refresh=1")
        self.assertEqual(status, 200)
        self.assertIsNotNone(data["tasks"][0]["images"]["final"])
        self.assertTrue(data["artifacts"]["confirm"][0]["url"].split("&v=")[1] != "0")

        status, task_detail, _ = _request(self.port, f"/api/tasks/{self.task['id']}")
        self.assertEqual(status, 200)
        self.assertIn("?v=", task_detail["image_urls"]["model"])
        self.assertNotIn("?v=0", task_detail["image_urls"]["model"])
        self.assertIn("?v=", task_detail["image_urls"]["final"])

        row = self.conn.execute(
            "SELECT * FROM tasks WHERE id=?", (self.task["id"],),
        ).fetchone()
        self.assertEqual(resolve_task_nas_final(row), confirm)

    def test_image_cache_headers_follow_version(self):
        url = f"/img/{self.task['id']}/model"
        status, _, headers = _request(self.port, url)
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "private, max-age=300")
        version = str(self.model.stat().st_mtime_ns)
        status, _, headers = _request(self.port, f"{url}?w=240&v={version}")
        self.assertEqual(status, 200)
        self.assertEqual(
            headers.get("Cache-Control"), "private, max-age=31536000, immutable",
        )
        status, _, headers = _request(self.port, f"{url}?w=240&v=stale")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("Cache-Control"), "no-store")

    def test_group_dates_and_filter(self):
        other_dir = self.root / "项目A" / "12月8日" / "货号2"
        model2 = other_dir / "模特图" / "1.png"
        write_png(model2)
        db.insert_task(
            self.conn, task_key="v2-2", project="项目A", sku="货号2",
            model_path=str(model2), model_hash="m2",
            face_path=None, face_hash=None,
            clothing_paths=[str(model2)], clothing_hashes=["c2"],
            task_type=TOP,
        )
        self.conn.commit()
        status, data, _ = _request(self.port, "/api/skus?status=all&refresh=1")
        self.assertEqual(status, 200)
        self.assertEqual(data["dates"], ["12月14日", "12月8日"])
        status, data, _ = _request(
            self.port,
            "/api/skus?status=all&refresh=1&date=" + urllib.parse.quote("12月8日"),
        )
        self.assertEqual(status, 200)
        self.assertEqual([g["sku"] for g in data["groups"]], ["货号2"])
        self.assertEqual(data["dates"], ["12月14日", "12月8日"])

    def test_finish_stage_job_and_status(self):
        confirm = self.sku_dir / "AI成品" / "确认图" / "1_AI.png"
        write_png(confirm, 80, 120, (10, 20, 30))
        with patch.object(stage_jobs, "start_job", return_value=Path("/tmp/x.log")) as start:
            status, data, _ = _request(
                self.port, f"/api/skus/{self.gid}/stage", "POST",
                {"stage": "finish", "force": True},
            )
        self.assertEqual(status, 202)
        self.assertEqual(data["stage"], "finish")
        self.assertIn("/status", data["status_url"])
        start.assert_called_once()
        self.assertEqual(start.call_args.args[4], "finish")
        self.assertTrue(start.call_args.args[6])
        status, st, _ = _request(self.port, data["status_url"])
        self.assertEqual(status, 200)
        self.assertEqual(st["status"], "RUNNING")
        self.assertEqual(st["stage"], "finish")
        self.assertIn("/log", st["log_url"])

    def test_finish_requires_confirm_images(self):
        status, data, _ = _request(
            self.port, f"/api/skus/{self.gid}/stage", "POST",
            {"stage": "finish", "force": True},
        )
        self.assertEqual(status, 400)
        self.assertIn("确认图", data["error"])

    def test_confirm_workflow_finish_runs_only_three_stages(self):
        import scripts.confirm_workflow as cw
        calls = []
        mocks = {
            "ratios": lambda *a, **kw: calls.append("ratios"),
            "detail": lambda *a, **kw: calls.append("detail"),
            "slice_all": lambda *a, **kw: calls.append("slice_all"),
            "audit_project": lambda *a, **kw: calls.append("audit_project"),
            "second_adjust": lambda *a, **kw: calls.append("second_adjust"),
        }
        with patch.object(cw, "load_env"), \
             patch.multiple(cw, **mocks), \
             patch.object(sys, "argv", [
                 "confirm_workflow.py", "--source", str(self.sku_dir.parent),
                 "--skus", "货号1", "--stage", "finish", "--project", "项目A",
             ]):
            self.assertEqual(cw.main(), 0)
        self.assertEqual(calls, ["ratios", "detail", "slice_all"])
        self.assertIn("finish", stage_jobs.STAGES)
        self.assertGreater(stage_jobs.TIMEOUTS["finish"], 3600)

    def test_redo_limits_plain_and_note_separate(self):
        self._set_review()
        status, body, _ = self._post_decision("redo_with_note", "")
        self.assertEqual(status, 400)
        self.assertIn("备注", body["error"])

        status, body, _ = self._post_decision("redo")
        self.assertEqual(status, 200, body)
        self._set_review()
        status, body, _ = self._post_decision("redo")
        self.assertEqual(status, 409)
        self.assertIn("1/1", body["error"])
        self.assertIn("带备注", body["error"])

        status, body, _ = self._post_decision("redo_with_note", "领口再圆一点")
        self.assertEqual(status, 200, body)
        self._set_review()
        status, body, _ = self._post_decision("redo")
        self.assertEqual(status, 409)
        status, body, _ = self._post_decision("redo_with_note", "背景更亮")
        self.assertEqual(status, 200, body)
        self._set_review()
        status, body, _ = self._post_decision("redo_with_note", "再试一次")
        self.assertEqual(status, 409)
        self.assertIn("2/2", body["error"])

        status, detail, _ = _request(self.port, f"/api/tasks/{self.task['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["redo_limits"]["plain"]["remaining"], 0)
        self.assertEqual(detail["redo_limits"]["note"]["remaining"], 0)

        status, group, _ = _request(self.port, f"/api/skus/{self.gid}?refresh=1")
        self.assertEqual(status, 200)
        limits = group["tasks"][0]["redo_limits"]
        self.assertEqual(limits["plain"]["used"], 1)
        self.assertEqual(limits["note"]["used"], 2)

        status, body, _ = self._post_decision("abandon")
        self.assertEqual(status, 200, body)

    def test_auto_decisions_do_not_consume_redo_quota(self):
        self._set_review()
        self.conn.execute(
            "INSERT INTO decisions(task_id, action, note, actor, from_status, to_status, created_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (self.task["id"], "redo", None, "folder-scan", "NEEDS_REVIEW", "REDO_QUEUED", "2026-01-01T00:00:00Z"),
        )
        self.conn.commit()
        status, detail, _ = _request(self.port, f"/api/tasks/{self.task['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(detail["redo_limits"]["plain"]["used"], 0)
        status, body, _ = self._post_decision("redo")
        self.assertEqual(status, 200, body)

    def test_concurrent_redo_only_one_succeeds(self):
        self._set_review()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self._post_decision("redo"), range(2)))
        statuses = sorted(item[0] for item in results)
        self.assertEqual(statuses, [200, 409])
        row = self.conn.execute(
            "SELECT COUNT(*) AS n FROM decisions WHERE task_id=? AND action='redo' AND actor='web'",
            (self.task["id"],),
        ).fetchone()
        self.assertEqual(row["n"], 1)


if __name__ == "__main__":
    unittest.main()
