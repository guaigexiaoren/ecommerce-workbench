import json
import tempfile
import unittest
from pathlib import Path

from helpers import build_demo_tree, build_role_tree, build_set_tree, make_cfg, write_png

import shutil

from app import db
from app.roles import BOTTOM, SET, TOP
from app.scanner import preflight_once, scan_once


class ScannerTest(unittest.TestCase):
    def _setup(self, td):
        base = Path(td)
        root = base / "素材"
        build_demo_tree(root)
        cfg = make_cfg(base, root)
        db.init_db(cfg)
        conn = db.connect(cfg)
        return cfg, conn, root

    def test_scan_creates_tasks_and_dedupes(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, conn, root = self._setup(td)
            try:
                first = scan_once(cfg, conn)
                self.assertEqual(first["created"], 2)  # 两张模特图
                second = scan_once(cfg, conn)
                self.assertEqual(second["created"], 0)
                count = conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]
                self.assertEqual(count, 2)
            finally:
                conn.close()

    def test_scan_filters_project_and_sku(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, conn, root = self._setup(td)
            try:
                shutil.copytree(root / "项目A", root / "项目B")
                shutil.copytree(
                    root / "项目A" / "货号1",
                    root / "项目A" / "货号2",
                )
                summary = scan_once(cfg, conn, projects=["项目A"], skus=["货号2"])
                self.assertEqual(summary["created"], 2)
                rows = conn.execute("SELECT project, sku FROM tasks").fetchall()
                self.assertEqual({(r["project"], r["sku"]) for r in rows}, {("项目A", "货号2")})
            finally:
                conn.close()

    def test_preflight_reports_ready_and_estimate(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, conn, root = self._setup(td)
            try:
                rows = preflight_once(cfg)
                self.assertEqual(len(rows), 1)
                self.assertTrue(rows[0]["ready"])
                self.assertEqual(rows[0]["estimated_image_calls"], 2)
            finally:
                conn.close()

    def test_ai_output_dir_is_ignored(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, conn, root = self._setup(td)
            try:
                scan_once(cfg, conn)
                write_png(root / "项目A" / "货号1" / "AI成品" / "old.png")
                scan_once(cfg, conn)
                count = conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"]
                self.assertEqual(count, 2)
            finally:
                conn.close()

    def test_face_missing_alert(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, conn, root = self._setup(td)
            try:
                for p in (root / "项目A" / "人脸图").iterdir():
                    p.unlink()
                summary = scan_once(cfg, conn)
                self.assertEqual(summary["created"], 0)
                alerts = conn.execute(
                    "SELECT * FROM alerts WHERE kind='face_missing'"
                ).fetchall()
                self.assertEqual(len(alerts), 1)
            finally:
                conn.close()

    def test_detail_too_few_does_not_create(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_role_tree(root, details=3)
            cfg = make_cfg(base, root)
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(cfg, conn)
                self.assertEqual(summary["created"], 0)
                alerts = conn.execute(
                    "SELECT * FROM alerts WHERE kind='detail_too_few'"
                ).fetchall()
                self.assertEqual(len(alerts), 1)
            finally:
                conn.close()

    def test_records_roles_and_type(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, conn, root = self._setup(td)
            try:
                scan_once(cfg, conn)
                row = conn.execute("SELECT * FROM tasks LIMIT 1").fetchone()
                self.assertEqual(row["task_type"], TOP)
                self.assertEqual(len(json.loads(row["clothing_roles"])), 7)
                self.assertEqual(len(json.loads(row["face_paths"])), 4)
                self.assertEqual(row["generation_mode"], "one_shot")
            finally:
                conn.close()

    def test_top_bottom_set_are_separate_task_groups(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_role_tree(root, TOP, "货号T", model_count=2)
            build_role_tree(root, BOTTOM, "货号B", model_count=2)
            build_set_tree(root, "货号S", model_count=1)
            cfg = make_cfg(base, root)
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(cfg, conn)
                self.assertEqual(summary["created"], 5)
                types = {
                    r["task_type"]: r["n"]
                    for r in conn.execute(
                        "SELECT task_type, COUNT(*) AS n FROM tasks GROUP BY task_type"
                    )
                }
                self.assertEqual(types[TOP], 2)
                self.assertEqual(types[BOTTOM], 2)
                self.assertEqual(types[SET], 1)
            finally:
                conn.close()

    def test_empty_other_part_does_not_make_set(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_role_tree(root, TOP, "货号T", model_count=1)
            build_role_tree(root, BOTTOM, "货号B", model_count=1)
            (root / "项目A" / "货号T" / "衣服图" / BOTTOM).mkdir()
            (root / "项目A" / "货号B" / "衣服图" / TOP).mkdir()
            cfg = make_cfg(base, root)
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(cfg, conn)
                self.assertEqual(summary["created"], 2)
                types = {
                    r["sku"]: r["task_type"]
                    for r in conn.execute("SELECT sku, task_type FROM tasks")
                }
                self.assertEqual(types, {"货号B": BOTTOM, "货号T": TOP})
            finally:
                conn.close()

    def test_empty_part_dirs_are_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            project = root / "项目A"
            for i in range(1, 5):
                write_png(project / "人脸图" / f"{i:02d}.png", 80, 80, (230, 200, 180))
            sku = project / "货号E"
            write_png(sku / "模特图" / "01.png", 64, 64)
            (sku / "衣服图" / TOP).mkdir(parents=True)
            (sku / "衣服图" / BOTTOM).mkdir()
            cfg = make_cfg(base, root)
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(cfg, conn)
                self.assertEqual(summary["created"], 0)
                alerts = conn.execute(
                    "SELECT * FROM alerts WHERE kind='task_type_unknown'"
                ).fetchall()
                self.assertEqual(len(alerts), 1)
            finally:
                conn.close()

    def test_legacy_layout_is_reported_not_silent(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            project = root / "项目A"
            for i in range(1, 5):
                write_png(project / "人脸图" / f"{i:02d}.png", 80, 80, (230, 200, 180))
            old = project / TOP / "货号1"
            write_png(old / "衣服图" / "白底图" / "01.png", 120, 160, (40, 80, 160))
            write_png(old / "模特图" / "01.png", 64, 64)
            cfg = make_cfg(base, root)
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(cfg, conn)
                self.assertEqual(summary["created"], 0)
                alerts = conn.execute(
                    "SELECT * FROM alerts WHERE kind='legacy_layout_removed'"
                ).fetchall()
                self.assertEqual(len(alerts), 1)
                rows = preflight_once(cfg)
                self.assertEqual(rows[0]["task_type"], "旧结构")
                self.assertIn("legacy_layout_removed", rows[0]["errors"])
            finally:
                conn.close()

    def test_task_type_unknown_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            project = root / "项目A"
            for i in range(1, 5):
                write_png(project / "人脸图" / f"{i:02d}.png", 80, 80, (230, 200, 180))
            sku = project / "货号X"
            write_png(sku / "衣服图" / "白底图" / "01.png", 120, 160, (40, 80, 160))
            write_png(sku / "模特图" / "01.png", 64, 64, (170, 180, 180))
            cfg = make_cfg(base, root)
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(cfg, conn)
                self.assertEqual(summary["created"], 0)
                alerts = conn.execute(
                    "SELECT * FROM alerts WHERE kind='task_type_unknown'"
                ).fetchall()
                self.assertEqual(len(alerts), 1)
                legacy = conn.execute(
                    "SELECT * FROM alerts WHERE kind='layout_legacy'"
                ).fetchall()
                self.assertEqual(legacy, [])
                rows = preflight_once(cfg)
                self.assertEqual(rows[0]["task_type"], "未判定")
                self.assertFalse(rows[0]["ready"])
                self.assertIn("task_type_unknown", rows[0]["errors"])
            finally:
                conn.close()

    def test_pause_file_skips_group(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, conn, root = self._setup(td)
            try:
                (root / "项目A" / "货号1" / "_暂缓.txt").write_text("暂缓", encoding="utf-8")
                summary = scan_once(cfg, conn)
                self.assertEqual(summary["created"], 0)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
