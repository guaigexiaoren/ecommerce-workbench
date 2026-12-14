from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from helpers import make_cfg, write_png

from app import db
from app.finalize_publish import publish_finalized
from app.qc import QC_ITEMS
from app.roles import TOP


def qc_all_pass() -> dict:
    return {
        "items": {
            name: {"verdict": "pass", "severity": 1, "reason": "", "evidence": ""}
            for name in QC_ITEMS
        },
        "overall": "pass",
    }


def make_task(base: Path, cfg, glasses: str = ""):
    sku = base / "素材" / "项目A" / "12.8" / "货号1"
    model = sku / "模特图" / "1.png"
    face = base / "face.png"
    garment = base / "garment.png"
    write_png(model, 80, 120)
    write_png(face, 64, 64, (230, 200, 180))
    write_png(garment, 80, 100, (40, 80, 160))
    conn = db.connect(cfg)
    try:
        row = db.insert_task(
            conn,
            task_key="key-1", project="项目A", sku="货号1",
            model_path=str(model), model_hash="m",
            face_path=str(face), face_hash="f",
            face_paths=[str(face)], face_hashes=["f"],
            clothing_paths=[str(garment)], clothing_hashes=["c"],
            task_type=TOP,
            clothing_roles=[{
                "part": TOP, "group": "整体", "role": "正面", "path": str(garment),
            }],
        )
        conn.execute(
            "UPDATE tasks SET prompt_json=? WHERE id=?",
            (json.dumps({
                "generation_face": str(face), "face_view": "正面",
                "skip_face": False, "glasses": glasses,
                "reference_plan": [
                    {"index": 1, "path": str(model), "kind": "model", "label": "底图"},
                    {"index": 2, "path": str(face), "kind": "face", "label": "人脸"},
                    {"index": 3, "path": str(garment), "kind": "overall", "label": "上装"},
                ],
            }, ensure_ascii=False), row["id"]),
        )
        conn.commit()
        return row["id"], sku, model, face, garment
    finally:
        conn.close()


class FinalizePublishTest(unittest.TestCase):
    def _run(self, td, *, qc=None, status="pass", glasses=""):
        base = Path(td)
        cfg = make_cfg(base)
        db.init_db(cfg)
        tid, sku, model, face, garment = make_task(base, cfg, glasses=glasses)
        run_dir = base / "batch_inswapper"
        task_dir = run_dir / f"task_{tid}"
        task_dir.mkdir(parents=True)
        final = task_dir / "final.png"
        write_png(final, 90, 120)
        if qc is not None:
            (task_dir / "final_qc.json").write_text(
                json.dumps(qc, ensure_ascii=False), encoding="utf-8")
        (run_dir / "summary.json").write_text(json.dumps({
            "results": [{
                "id": tid, "status": status, "final": str(final),
                "qc": qc or {},
            }],
        }, ensure_ascii=False), encoding="utf-8")
        summary = publish_finalized(cfg, run_dir)
        return cfg, tid, sku, summary

    def test_pass_goes_to_success(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, tid, sku, summary = self._run(td, qc=qc_all_pass())
            self.assertEqual(summary["delivered"], 1)
            self.assertTrue((sku / "AI成品" / "成功对比图" / "1_AI.png").exists())
            self.assertTrue((sku / "AI成品" / "成功对比图" / "1_对比.jpg").exists())
            self.assertFalse((sku / "AI成品" / "人工审核" / "1_AI.png").exists())
            conn = db.connect(cfg)
            try:
                task = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
                self.assertEqual(task["qc_overall"], "pass")
                self.assertEqual(task["status"], "NEEDS_REVIEW")
            finally:
                conn.close()

    def test_sunglasses_pass_still_goes_to_review(self):
        with tempfile.TemporaryDirectory() as td:
            cfg, tid, sku, summary = self._run(
                td, qc=qc_all_pass(), glasses="sunglasses",
            )
            self.assertEqual(summary["delivered"], 1)
            self.assertTrue((sku / "AI成品" / "人工审核" / "1_AI.png").exists())
            self.assertFalse((sku / "AI成品" / "成功对比图" / "1_AI.png").exists())
            conn = db.connect(cfg)
            try:
                task = conn.execute(
                    "SELECT * FROM tasks WHERE id=?", (tid,),
                ).fetchone()
                self.assertEqual(task["qc_overall"], "manual")
            finally:
                conn.close()

    def test_manual_goes_to_review(self):
        with tempfile.TemporaryDirectory() as td:
            qc = qc_all_pass()
            qc["items"]["face_identity"] = {
                "verdict": "fail", "severity": 3, "reason": "不是目标脸", "evidence": "",
            }
            _, _, sku, summary = self._run(td, qc=qc, status="manual")
            self.assertEqual(summary["delivered"], 1)
            self.assertTrue((sku / "AI成品" / "人工审核" / "1_AI.png").exists())
            self.assertFalse((sku / "AI成品" / "成功对比图" / "1_AI.png").exists())

    def test_skip_face_goes_to_review(self):
        with tempfile.TemporaryDirectory() as td:
            _, _, sku, summary = self._run(td, qc={}, status="skip_face")
            self.assertEqual(summary["delivered"], 1)
            self.assertTrue((sku / "AI成品" / "人工审核" / "1_AI.png").exists())
            self.assertFalse((sku / "AI成品" / "成功对比图" / "1_AI.png").exists())

    def test_done_task_is_not_republished(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = make_cfg(base)
            db.init_db(cfg)
            tid, sku, _, _, _ = make_task(base, cfg)
            conn = db.connect(cfg)
            try:
                conn.execute("UPDATE tasks SET status='DONE' WHERE id=?", (tid,))
                conn.commit()
            finally:
                conn.close()
            run_dir = base / "batch_inswapper"
            task_dir = run_dir / f"task_{tid}"
            task_dir.mkdir(parents=True)
            final = task_dir / "final.png"
            write_png(final, 90, 120)
            (run_dir / "summary.json").write_text(json.dumps({
                "results": [{"id": tid, "status": "pass", "final": str(final),
                             "qc": qc_all_pass()}],
            }), encoding="utf-8")
            summary = publish_finalized(cfg, run_dir)
            self.assertEqual(summary["skipped"], 1)
            self.assertEqual(summary["delivered"], 0)
            self.assertFalse((sku / "AI成品" / "成功对比图" / "1_AI.png").exists())


if __name__ == "__main__":
    unittest.main()
