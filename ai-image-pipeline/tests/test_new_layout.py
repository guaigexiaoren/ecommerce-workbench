import tempfile
import unittest
from pathlib import Path

from helpers import make_cfg, write_png

from app import db
from app.roles import BOTTOM, SET, TOP, detect_task_type
from app.scanner import preflight_once, scan_once, scope_from_options


def build_new_tree(root: Path, project: str = "项目A", date: str = "12.8",
                   sku: str = "货号1", parts=(TOP, BOTTOM)) -> Path:
    project_dir = root / project
    sku_dir = project_dir / date / sku
    write_png(sku_dir / "模特图" / "01.png")
    write_png(sku_dir / "衣服图" / "上身效果" / "01.png")
    for part in parts:
        write_png(sku_dir / "衣服图" / part / "白底图" / "01.png")
        write_png(sku_dir / "衣服图" / part / "白底图" / "02.png")
        for role in ("领口", "袖口", "口袋", "拉链"):
            write_png(sku_dir / "衣服图" / part / "细节" / role / "01.png")
    face_dir = root / "固定资料库" / "人脸库" / f"{project}人脸图"
    write_png(face_dir / "face.png")
    return project_dir


class NewLayoutTest(unittest.TestCase):
    def _cfg(self, base: Path, root: Path):
        return make_cfg(
            base, root,
            layout="project_date",
            fixed_library=str(root / "固定资料库"),
            min_face_images=1,
        )

    def test_scan_set_task_from_project_date(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_new_tree(root)
            cfg = self._cfg(base, root)
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(cfg, conn, projects=["项目A"])
                self.assertEqual(summary["created"], 1)
                task = conn.execute("SELECT * FROM tasks").fetchone()
                self.assertEqual(task["project"], "项目A")
                self.assertEqual(task["sku"], "货号1")
                self.assertEqual(task["task_type"], SET)
                self.assertIn("/12.8/货号1/", task["model_path"])
                self.assertIn("固定资料库/人脸库/项目A人脸图", task["face_path"])
                for name in ("成功对比图", "人工审核", "确认图"):
                    self.assertTrue((root / "项目A" / "12.8" / "货号1" / "AI成品" / name).is_dir())
            finally:
                conn.close()

    def test_scan_date_filter(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_new_tree(root, date="12.8", sku="货号1")
            build_new_tree(root, date="12.9", sku="货号2")
            cfg = self._cfg(base, root)
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(cfg, conn, projects=["项目A"], dates=["12.8"])
                self.assertEqual(summary["created"], 1)
                task = conn.execute("SELECT model_path FROM tasks").fetchone()
                self.assertIn("/12.8/", task["model_path"])
                self.assertNotIn("/12.9/", task["model_path"])
            finally:
                conn.close()

    def test_face_name_override(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_new_tree(root, project="君君项目", date="12月11", sku="货号1")
            face_src = root / "固定资料库" / "人脸库" / "君君项目人脸图"
            face_dst = root / "固定资料库" / "人脸库" / "君君人脸图"
            face_src.rename(face_dst)
            cfg = self._cfg(base, root)
            cfg.face_name = "君君"
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(cfg, conn, projects=["君君项目"])
                self.assertEqual(summary["created"], 1)
                task = conn.execute("SELECT face_path FROM tasks").fetchone()
                self.assertIn("君君人脸图", task["face_path"])
            finally:
                conn.close()

    def test_detect_top_only_and_bottom_only(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            top = root / "top" / "衣服图"
            bottom = root / "bottom" / "衣服图"
            write_png(top / "上装" / "白底图" / "01.png")
            write_png(bottom / "下装" / "细节" / "腰头" / "01.png")
            self.assertEqual(detect_task_type(top), TOP)
            self.assertEqual(detect_task_type(bottom), BOTTOM)
            write_png(top / "下装" / "白底图" / "01.png")
            self.assertEqual(detect_task_type(top), SET)

    def test_scan_targets_only_selected_directory(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_new_tree(root, date="12.8", sku="货号1")
            build_new_tree(root, date="12.8", sku="货号2")
            build_new_tree(root, date="12.9", sku="货号1")
            cfg = self._cfg(base, root)
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(
                    cfg, conn, projects=["项目A"],
                    targets={("项目A", "12.8", "货号1")},
                )
                self.assertEqual(summary["created"], 1)
                rows = conn.execute("SELECT sku, model_path FROM tasks").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["sku"], "货号1")
                self.assertIn("/12.8/货号1/", rows[0]["model_path"])
                self.assertFalse(
                    (root / "项目A" / "12.8" / "货号2" / "AI成品").exists()
                )
                self.assertFalse(
                    (root / "项目A" / "12.9" / "货号1" / "AI成品").exists()
                )
            finally:
                conn.close()

    def test_scan_empty_targets_creates_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_new_tree(root, date="12.8", sku="货号1")
            cfg = self._cfg(base, root)
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(cfg, conn, projects=["项目A"], targets=set())
                self.assertEqual(summary["created"], 0)
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) AS n FROM tasks").fetchone()["n"], 0
                )
                self.assertFalse((root / "项目A" / "12.8" / "货号1" / "AI成品").exists())
            finally:
                conn.close()

    def test_preflight_marks_settling_unready(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_new_tree(root, date="12.8", sku="货号1")
            cfg = self._cfg(base, root)
            cfg.settle_seconds = 100
            rows = preflight_once(cfg, projects=["项目A"])
            self.assertEqual(len(rows), 1)
            self.assertTrue(rows[0]["settling"])
            self.assertFalse(rows[0]["ready"])

    def test_paused_date_directory_is_skipped(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_new_tree(root, date="12.11", sku="货号1")
            build_new_tree(root, date="12.12", sku="货号2")
            (root / "项目A" / "12.11" / "_暂缓.txt").write_text("不做", encoding="utf-8")
            cfg = self._cfg(base, root)
            rows = preflight_once(cfg, projects=["项目A"])
            self.assertEqual([r["date"] for r in rows], ["12.12"])
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(cfg, conn, projects=["项目A"])
                self.assertEqual(summary["created"], 1)
                task = conn.execute("SELECT model_path FROM tasks").fetchone()
                self.assertIn("/12.12/", task["model_path"])
            finally:
                conn.close()

    def test_scope_from_options(self):
        scope = scope_from_options({"scan_projects": ["浪清项目"]})
        self.assertEqual(scope.projects, ("浪清项目",))
        self.assertTrue(scope.allows("浪清项目", "12月14日", "货号1"))
        self.assertFalse(scope.allows("君君项目", "12月14日", "货号1"))
        scope = scope_from_options({
            "scan": {"projects": ["项目A"], "dates": ["12.8"], "skus": ["货号1"]},
        })
        self.assertTrue(scope.allows("项目A", "12.8", "货号1"))
        self.assertFalse(scope.allows("项目A", "12.9", "货号1"))
        self.assertFalse(scope.allows("项目A", "12.8", "货号2"))
        self.assertIsNone(scope_from_options({}))


if __name__ == "__main__":
    unittest.main()
