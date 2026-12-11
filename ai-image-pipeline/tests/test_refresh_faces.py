import json
import tempfile
import unittest
from pathlib import Path

from helpers import make_cfg, write_png

from app import db
from app.roles import TOP
import scripts.refresh_faces as refresh


class EntryTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.cfg = make_cfg(self.base)
        db.init_db(self.cfg)
        self.source = self.base / "项目A"
        (self.source / "人脸图").mkdir(parents=True)
        self.face = self.source / "人脸图" / "1_正面.png"
        self.angle = self.source / "人脸图" / "2_左45_left45.png"
        write_png(self.face)
        write_png(self.angle)
        self.model = self.base / "model.png"
        write_png(self.model)

    def tearDown(self):
        self.td.cleanup()

    def add_task(self, prompt=None, final="", face_paths=None):
        conn = db.connect(self.cfg)
        task = db.insert_task(
            conn,
            task_key=f"task-{len(conn.execute('select * from tasks').fetchall())}",
            project="p",
            sku="s",
            model_path=str(self.model),
            model_hash="m",
            face_path=str(self.face),
            face_hash="f",
            clothing_paths=[],
            clothing_hashes=[],
            face_paths=face_paths or [str(self.face)],
            task_type=TOP,
        )
        conn.execute(
            "UPDATE tasks SET prompt_json=?, final_path=? WHERE id=?",
            (json.dumps({
                "skip_face": bool((prompt or {}).get("skip_face")),
                "reference_plan": [],
            }), final, task["id"]),
        )
        conn.commit()
        conn.close()
        return task["id"]

    def test_build_db_entries_filters_new_flow_and_skip_face(self):
        old = self.base / "old.jpg"
        write_png(old)
        new = self.base / "inswapper_all" / "task_9" / "final.jpg"
        write_png(new)
        old_id = self.add_task(final=str(old))
        self.add_task(final=str(new))
        self.add_task(prompt={"skip_face": True}, final=str(old))

        entries = refresh.build_db_entries(
            self.cfg, "12.8", self.source, self.base / "out"
        )
        self.assertEqual([e["task_id"] for e in entries], [old_id])
        self.assertTrue(entries[0]["out"].endswith("final.jpg"))
        self.assertEqual(entries[0]["model_path"], str(self.model))

    def test_build_db_entries_uses_variantb_fallback(self):
        tid = self.add_task(final="")
        fallback = self.cfg.run_dir / "face_flow" / "artifacts" / f"task_{tid}" / "variantB.png"
        write_png(fallback)
        entries = refresh.build_db_entries(
            self.cfg, "zhouzhou", self.source, self.base / "out"
        )
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["task_id"], tid)
        self.assertEqual(entries[0]["source"], str(fallback))
        self.assertIn(str(self.angle), entries[0]["faces"])

    def test_build_db_entries_no_source(self):
        tid = self.add_task(final=str(self.base / "missing.jpg"))
        entries = refresh.build_db_entries(
            self.cfg, "12.8", self.source, self.base / "out"
        )
        self.assertEqual(entries[0]["task_id"], tid)
        self.assertEqual(entries[0]["status"], "error")
        self.assertEqual(entries[0]["error"], "no_source")

    def test_build_dir_entries(self):
        for sku, names in {
            "SKU1": ["a_AI.jpg", "b_AI.jpg"],
            "SKU2": ["c_AI.jpg"],
        }.items():
            for name in names:
                write_png(self.source / sku / "待换脸图" / name)
            (self.source / sku / "待换脸图" / ".DS_Store").write_text("x")
        entries = refresh.build_dir_entries(self.source, self.base / "out")
        self.assertEqual(len(entries), 3)
        self.assertEqual({e["sku"] for e in entries}, {"SKU1", "SKU2"})
        self.assertTrue(all(e["faces"] for e in entries))
        self.assertTrue(entries[0]["out"].endswith(".jpg"))


class ReferenceTest(unittest.TestCase):
    def test_front_is_default(self):
        faces = ["/a/1_正面_人.jpg", "/a/2_右45_人_right45.jpg"]
        self.assertEqual(refresh.select_reference(faces, 45), "/a/1_正面_人.jpg")
        self.assertEqual(refresh.select_reference(faces, 45, "auto"),
                         "/a/2_右45_人_right45.jpg")

    def test_empty(self):
        self.assertEqual(refresh.select_reference([], 0), "")


class DecisionTest(unittest.TestCase):
    def test_needs_qc(self):
        self.assertFalse(refresh.needs_qc(0.60, 5, 0.55, 10))
        self.assertTrue(refresh.needs_qc(0.50, 5, 0.55, 10))
        self.assertTrue(refresh.needs_qc(0.60, 12, 0.55, 10))
        self.assertTrue(refresh.needs_qc(None, 0, 0.55, 10))
        self.assertTrue(refresh.needs_qc(0.60, None, 0.55, 10))

    def test_qc_ok(self):
        self.assertTrue(refresh.qc_ok({
            "face_is_target": "pass", "pose_preserved": True,
            "image_quality": "pass",
        }))
        self.assertFalse(refresh.qc_ok({
            "face_is_target": "fail", "pose_preserved": True,
            "image_quality": "pass",
        }))
        self.assertFalse(refresh.qc_ok({
            "face_is_target": "pass", "pose_preserved": False,
            "image_quality": "pass",
        }))
        self.assertFalse(refresh.qc_ok({
            "face_is_target": "pass", "pose_preserved": True,
            "image_quality": "fail",
        }))
        self.assertTrue(refresh.qc_ok({
            "face_is_target": "pass", "pose_preserved": True,
        }))


if __name__ == "__main__":
    unittest.main()
