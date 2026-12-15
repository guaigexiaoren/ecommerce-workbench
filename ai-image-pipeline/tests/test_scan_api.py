from __future__ import annotations

import json
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from helpers import make_cfg

from app import db
from app.config import Config
from app.review import make_server
from app.scanner import scope_from_options
from test_new_layout import build_new_tree


def _call(port: int, path: str, method: str = "GET", payload=None,
          token: str | None = "test-token"):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Review-Token"] = token
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data, headers=headers, method=method,
    )
    try:
        with urllib.request.urlopen(req) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw[:1] == b"{" else raw.decode()
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            body = json.loads(raw)
        except ValueError:
            body = raw.decode("utf-8", "replace")
        return exc.code, body


class ScanApiTest(unittest.TestCase):
    def _cfg(self, base: Path, root: Path) -> Config:
        return make_cfg(
            base, root,
            layout="project_date",
            fixed_library=str(root / "固定资料库"),
            min_face_images=1,
        )

    def _start(self, cfg: Config, scan_scope=None) -> int:
        server = make_server(cfg, scan_scope=scan_scope)
        threading.Thread(target=server.serve_forever, daemon=True).start()

        def stop():
            server.shutdown()
            server.server_close()

        self.addCleanup(stop)
        return server.server_address[1]

    def _task_count(self, cfg: Config) -> int:
        conn = db.connect(cfg)
        try:
            return conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]
        finally:
            conn.close()

    def test_preview_lists_only_ready_unprocessed_scope(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_new_tree(root, project="项目A", date="12.8", sku="货号1")
            build_new_tree(root, project="项目A", date="12.8", sku="货号2")
            shutil.rmtree(root / "项目A" / "12.8" / "货号2" / "衣服图" / "上装" / "细节")
            shutil.rmtree(root / "项目A" / "12.8" / "货号2" / "衣服图" / "下装" / "细节")
            build_new_tree(root, project="项目B", date="12.8", sku="货号B1")
            cfg = self._cfg(base, root)
            db.init_db(cfg)
            port = self._start(cfg, scope_from_options({"scan_projects": ["项目A"]}))
            status, data = _call(port, "/api/scan/preview")
            self.assertEqual(status, 200)
            self.assertEqual(data["scope"]["projects"], ["项目A"])
            self.assertEqual([r["sku"] for r in data["ready"]], ["货号1"])
            self.assertEqual([r["sku"] for r in data["blocked"]], ["货号2"])
            self.assertIn("细节图数量不足", data["blocked"][0]["reasons"][0])
            self.assertEqual(data["existing"], 0)
            self.assertEqual(data["totals"]["tasks"], 1)
            self.assertEqual(self._task_count(cfg), 0)
            self.assertFalse(
                (root / "项目A" / "12.8" / "货号1" / "AI成品").exists()
            )

    def test_preview_requires_scope_and_existing_root(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_new_tree(root, project="项目A", date="12.8", sku="货号1")
            cfg = self._cfg(base, root)
            db.init_db(cfg)
            port = self._start(cfg, None)
            status, data = _call(port, "/api/scan/preview")
            self.assertEqual(status, 409)
            self.assertIn("范围", data["error"])

            missing = base / "不存在"
            cfg2 = make_cfg(
                base / "case2", missing,
                layout="project_date",
                fixed_library=str(root / "固定资料库"),
                min_face_images=1,
            )
            db.init_db(cfg2)
            port2 = self._start(cfg2, scope_from_options({"scan_projects": ["项目A"]}))
            status, data = _call(port2, "/api/scan/preview")
            self.assertEqual(status, 503)
            self.assertIn("NAS", data["error"])

    def test_scan_requires_auth_and_rejects_invalid_targets(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_new_tree(root, project="项目A", date="12.8", sku="货号1")
            build_new_tree(root, project="项目B", date="12.8", sku="货号B1")
            cfg = self._cfg(base, root)
            db.init_db(cfg)
            port = self._start(cfg, scope_from_options({"scan_projects": ["项目A"]}))
            status, _ = _call(port, "/api/scan", "POST", {"targets": []}, token=None)
            self.assertEqual(status, 403)
            status, _ = _call(port, "/api/scan", "POST", {"targets": []})
            self.assertEqual(status, 400)
            status, _ = _call(port, "/api/scan", "POST", {
                "targets": [{"project": "项目B", "date": "12.8", "sku": "货号B1"}],
            })
            self.assertEqual(status, 400)
            status, _ = _call(port, "/api/scan", "POST", {
                "targets": [{"project": "项目A", "date": "12.8", "sku": "../x"}],
            })
            self.assertEqual(status, 400)
            self.assertEqual(self._task_count(cfg), 0)

    def test_scan_creates_selected_clears_cache_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_new_tree(root, project="项目A", date="12.8", sku="货号1")
            build_new_tree(root, project="项目A", date="12.8", sku="货号2")
            cfg = self._cfg(base, root)
            db.init_db(cfg)
            port = self._start(cfg, scope_from_options({"scan_projects": ["项目A"]}))
            status, before = _call(port, "/api/skus?status=all")
            self.assertEqual(status, 200)
            self.assertEqual(before["groups"], [])

            target = {"project": "项目A", "date": "12.8", "sku": "货号1"}
            status, data = _call(port, "/api/scan", "POST", {"targets": [target]})
            self.assertEqual(status, 200)
            self.assertEqual(data["created"], 1)
            self.assertEqual(self._task_count(cfg), 1)
            self.assertTrue(
                (root / "项目A" / "12.8" / "货号1" / "AI成品").is_dir()
            )
            self.assertFalse(
                (root / "项目A" / "12.8" / "货号2" / "AI成品").exists()
            )
            status, listed = _call(port, "/api/skus?status=all")
            self.assertEqual(status, 200)
            self.assertEqual([g["sku"] for g in listed["groups"]], ["货号1"])

            status, again = _call(port, "/api/scan", "POST", {"targets": [target]})
            self.assertEqual(status, 200)
            self.assertEqual(again["created"], 0)
            self.assertEqual(again["accepted"], 0)
            self.assertEqual(again["dropped"][0]["sku"], "货号1")
            self.assertEqual(self._task_count(cfg), 1)

            status, preview = _call(port, "/api/scan/preview")
            self.assertEqual(status, 200)
            self.assertEqual([r["sku"] for r in preview["ready"]], ["货号2"])
            self.assertEqual(preview["existing"], 1)

    def test_scan_root_missing_returns_503(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            missing = base / "不存在"
            cfg = make_cfg(
                base, missing,
                layout="project_date",
                fixed_library=str(base / "固定资料库"),
                min_face_images=1,
            )
            db.init_db(cfg)
            port = self._start(cfg, scope_from_options({"scan_projects": ["项目A"]}))
            status, data = _call(port, "/api/scan", "POST", {
                "targets": [{"project": "项目A", "date": "12.8", "sku": "货号1"}],
            })
            self.assertEqual(status, 503)
            self.assertIn("NAS", data["error"])


if __name__ == "__main__":
    unittest.main()
