from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote
from unittest.mock import patch

from helpers import make_cfg, write_png

from app import db, sku_groups
from app.config import Config
from app.pipeline import Pipeline
from app.review import make_server
from app.scanner import ScanScope
from app.util import now_iso


def _call(port: int, path: str, method: str = "GET", payload=None,
          token: str | None = "test-token", cookie: str | None = None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Review-Token"] = token
    if cookie:
        headers["Cookie"] = cookie
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{quote(path, safe='/?=&%')}",
        data=data, headers=headers, method=method,
    )
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw[:1] == b"{" else raw
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw)
        except ValueError:
            body = raw.decode("utf-8", "replace")
        return exc.code, body


class ReviewProjectScopeTest(unittest.TestCase):
    def _mixed_db(self, base: Path):
        root = base / "素材"
        cfg = make_cfg(
            base, root,
            layout="project_date",
            fixed_library=str(root / "固定资料库"),
            min_face_images=1,
            concurrency=1,
        )
        db.init_db(cfg)
        conn = db.connect(cfg)
        tasks = {}
        gids = {}
        try:
            for project, sku in (("项目A", "货号A1"), ("项目B", "货号B1")):
                sku_dir = root / project / "12.8" / sku
                model = sku_dir / "模特图" / "1.png"
                write_png(model)
                success = sku_dir / "AI成品" / "成功对比图" / "1_AI.png"
                write_png(success, 80, 120)
                row = db.insert_task(
                    conn,
                    task_key=f"scope-{project}",
                    project=project, sku=sku,
                    model_path=str(model), model_hash=f"m-{project}",
                    face_path=None, face_hash=None,
                    clothing_paths=[str(model)], clothing_hashes=[f"c-{project}"],
                    task_type="上装",
                )
                conn.execute(
                    "UPDATE tasks SET status='NEEDS_REVIEW', final_path=?, "
                    "qc_overall='pass' WHERE id=?",
                    (str(success), row["id"]),
                )
                conn.execute(
                    "INSERT INTO api_calls(task_id,stage,attempt,model,endpoint,state,created_at) "
                    "VALUES(?,'generate',0,'m','/x','succeeded',?)",
                    (row["id"], now_iso()),
                )
                db.add_alert(
                    conn, "model_missing", project=project, sku=sku,
                    detail=f"{project} 缺图",
                )
                gid = sku_groups.encode_group_id(project, "12.8", sku)
                conn.execute(
                    "INSERT INTO sku_jobs(group_key,project,date,sku,stage,status,created_at) "
                    "VALUES(?,?,?,?,?,?,?)",
                    (gid, project, "12.8", sku, "ratios", "SUCCEEDED", now_iso()),
                )
                conn.execute(
                    "UPDATE api_calls SET state='unknown' WHERE task_id=? AND id="
                    "(SELECT MIN(id) FROM api_calls WHERE task_id=?)",
                    (row["id"], row["id"]),
                )
                tasks[project] = row["id"]
                gids[project] = gid
            conn.commit()
        finally:
            conn.close()
        return cfg, root, tasks, gids

    def _start(self, cfg: Config, **kwargs) -> int:
        server = make_server(cfg, **kwargs)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def stop():
            server.shutdown()
            server.server_close()

        self.addCleanup(stop)
        return server.server_address[1]

    def test_all_endpoints_are_limited_to_project_scope(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg, root, tasks, gids = self._mixed_db(base)
            port = self._start(
                cfg, scan_scope=ScanScope(("项目A",)),
            )

            status, overview = _call(port, "/api/overview")
            self.assertEqual(status, 200)
            self.assertEqual(overview["counts"], {"NEEDS_REVIEW": 1})
            self.assertEqual(overview["projects"], ["项目A"])
            self.assertEqual(overview["project_scope"], ["项目A"])
            self.assertEqual(overview["paid_calls_today"], 1)
            self.assertEqual(overview["unknown_calls"], 1)
            self.assertEqual([a["project"] for a in overview["alerts"]], ["项目A"])

            status, payload = _call(port, "/api/tasks?status=all")
            self.assertEqual(status, 200)
            self.assertEqual([t["project"] for t in payload["tasks"]], ["项目A"])
            status, payload = _call(port, "/api/tasks?status=all&project=项目B")
            self.assertEqual(status, 200)
            self.assertEqual(payload["tasks"], [])

            status, payload = _call(port, "/api/skus?status=all")
            self.assertEqual(status, 200)
            self.assertEqual([g["project"] for g in payload["groups"]], ["项目A"])
            status, payload = _call(port, "/api/skus?status=all&project=项目B")
            self.assertEqual(status, 200)
            self.assertEqual(payload["groups"], [])

            # 任务、决策、SKU、阶段、日志、图片都不能跨项目访问
            status, _ = _call(port, f"/api/tasks/{tasks['项目B']}")
            self.assertEqual(status, 404)
            status, _ = _call(
                port, f"/api/tasks/{tasks['项目B']}/decision", "POST",
                {"action": "abandon"},
            )
            self.assertEqual(status, 404)
            status, _ = _call(port, f"/api/skus/{gids['项目B']}")
            self.assertEqual(status, 404)
            status, _ = _call(
                port, f"/api/skus/{gids['项目B']}/stage", "POST",
                {"stage": "ratios"},
            )
            self.assertEqual(status, 404)
            status, _ = _call(port, f"/api/skus/{gids['项目B']}/sync-confirm", "POST", {})
            self.assertEqual(status, 404)
            status, _ = _call(
                port, f"/api/skus/{gids['项目B']}/confirm-order", "POST",
                {"keys": []},
            )
            self.assertEqual(status, 404)
            status, _ = _call(port, f"/api/skus/{gids['项目B']}/jobs/1/log")
            self.assertEqual(status, 404)
            status, _ = _call(port, f"/img/{tasks['项目B']}/model")
            self.assertEqual(status, 404)
            status, _ = _call(
                port, f"/img/sku/{gids['项目B']}/success/1_AI.png",
            )
            self.assertEqual(status, 404)

            # A 的读取正常
            status, detail = _call(port, f"/api/tasks/{tasks['项目A']}")
            self.assertEqual(status, 200)
            self.assertEqual(detail["project"], "项目A")
            status, _ = _call(port, f"/api/skus/{gids['项目A']}")
            self.assertEqual(status, 200)
            status, image = _call(port, f"/img/{tasks['项目A']}/model")
            self.assertEqual(status, 200)
            self.assertTrue(image)
            status, image = _call(
                port, f"/img/sku/{gids['项目A']}/success/1_AI.png",
            )
            self.assertEqual(status, 200)
            self.assertTrue(image)
            status, data = _call(
                port, f"/api/skus/{gids['项目A']}/stage", "POST",
                {"stage": "ratios"},
            )
            self.assertEqual(status, 400)
            self.assertIn("确认图", data["error"])

            # B 的任务状态没有被修改
            conn = db.connect(cfg)
            try:
                row = conn.execute(
                    "SELECT status FROM tasks WHERE id=?", (tasks["项目B"],),
                ).fetchone()
                self.assertEqual(row["status"], "NEEDS_REVIEW")
            finally:
                conn.close()

            # 扫描预览和创建也不能越过项目范围
            status, preview = _call(port, "/api/scan/preview")
            self.assertEqual(status, 200)
            self.assertEqual(preview["scope"]["projects"], ["项目A"])
            self.assertTrue(all(
                item["project"] == "项目A"
                for item in (preview["ready"] + preview["blocked"])
            ))
            status, _ = _call(port, "/api/scan", "POST", {
                "targets": [{"project": "项目B", "date": "12.8", "sku": "货号B1"}],
            })
            self.assertEqual(status, 400)

    def test_empty_and_unscoped_modes(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg, root, tasks, gids = self._mixed_db(base)

            empty_port = self._start(cfg, project_scope=())
            status, overview = _call(empty_port, "/api/overview")
            self.assertEqual(status, 200)
            self.assertEqual(overview["counts"], {})
            self.assertEqual(overview["projects"], [])
            self.assertEqual(overview["project_scope"], [])
            status, payload = _call(empty_port, "/api/tasks?status=all")
            self.assertEqual(payload["tasks"], [])
            status, payload = _call(empty_port, "/api/skus?status=all")
            self.assertEqual(payload["groups"], [])
            status, _ = _call(empty_port, f"/api/tasks/{tasks['项目A']}")
            self.assertEqual(status, 404)
            status, _ = _call(empty_port, f"/api/skus/{gids['项目A']}")
            self.assertEqual(status, 404)

            legacy_port = self._start(cfg)
            status, overview = _call(legacy_port, "/api/overview")
            self.assertEqual(status, 200)
            self.assertEqual(overview["counts"], {"NEEDS_REVIEW": 2})
            self.assertIsNone(overview["project_scope"])
            status, payload = _call(legacy_port, "/api/tasks?status=all")
            self.assertEqual(
                sorted(t["project"] for t in payload["tasks"]),
                ["项目A", "项目B"],
            )

    def test_cookie_names_are_isolated_by_port(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            cfg = make_cfg(base, root)
            db.init_db(cfg)
            port1 = self._start(cfg)
            port2 = self._start(cfg)
            self.assertNotEqual(port1, port2)

            def cookies_for(port: int):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/?token=test-token",
                )
                with urllib.request.urlopen(req) as resp:
                    return resp.headers.get_all("Set-Cookie") or []

            c1 = "\n".join(cookies_for(port1))
            c2 = "\n".join(cookies_for(port2))
            self.assertIn(f"review_auth_{port1}=test-token", c1)
            self.assertIn(f"review_csrf_{port1}=test-token", c1)
            self.assertIn(f"review_auth_{port2}=test-token", c2)
            self.assertIn(f"review_csrf_{port2}=test-token", c2)

            status, _ = _call(
                port1, "/api/overview", token=None,
                cookie=f"review_auth_{port1}=test-token",
            )
            self.assertEqual(status, 200)
            status, _ = _call(
                port1, "/api/overview", token=None,
                cookie=f"review_auth_{port2}=test-token",
            )
            self.assertEqual(status, 401)
            status, _ = _call(
                port1, "/api/overview", token=None,
                cookie="review_auth=test-token",
            )
            self.assertEqual(status, 401)

    def test_worker_claim_is_limited_to_project_scope(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg, root, tasks, gids = self._mixed_db(base)
            conn = db.connect(cfg)
            try:
                conn.execute("UPDATE tasks SET status='PENDING', final_path=NULL")
                conn.commit()
                pipeline = Pipeline(cfg, projects=["项目A"])
                first = pipeline.claim(conn)
                self.assertIsNotNone(first)
                self.assertEqual(first["project"], "项目A")
                second = pipeline.claim(conn)
                self.assertIsNone(second)
                row = conn.execute(
                    "SELECT status FROM tasks WHERE id=?", (tasks["项目B"],),
                ).fetchone()
                self.assertEqual(row["status"], "PENDING")
            finally:
                conn.close()

    def test_review_start_passes_project_scope_to_worker(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = make_cfg(base, base / "素材", concurrency=1)
            seen = []

            class FakePipeline:
                def __init__(self, cfg, stop_event=None, projects=None, **kwargs):
                    seen.append(projects)

                def worker_loop(self):
                    return None

            class DummyServer:
                def serve_forever(self):
                    return None

                def server_close(self):
                    return None

            from app import __main__ as cli
            with patch.object(cli, "Pipeline", FakePipeline), \
                 patch.object(cli, "make_server", return_value=DummyServer()) as mock_server:
                cli.cmd_review_only(cfg, scan_scope=ScanScope(("项目A",)))
            self.assertTrue(seen)
            self.assertTrue(all(projects == ["项目A"] for projects in seen))
            mock_server.assert_called_once()
            self.assertEqual(
                mock_server.call_args.kwargs["scan_scope"].projects, ("项目A",),
            )


if __name__ == "__main__":
    unittest.main()
