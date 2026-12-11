import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np

from helpers import make_cfg, write_png

from app import api88, db
from app.qc import QC_ITEMS
from app.roles import TOP
import scripts.finalize_with_inswapper as finalize


def pass_qc():
    return {
        "items": {
            name: {"verdict": "pass", "severity": 1, "reason": "", "evidence": ""}
            for name in QC_ITEMS
        }
    }


class FakeApp:
    def __init__(self, *args, **kwargs):
        pass

    def prepare(self, *args, **kwargs):
        pass


class FakeSwapper:
    def get(self, img, src_face, ref_face, paste_back=True):
        return img


class FinalizeTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.cfg = make_cfg(self.base)
        db.init_db(self.cfg)

        self.model = self.base / "model.png"
        self.face = self.base / "1_正面_face.png"
        self.top = self.base / "top.png"
        write_png(self.model)
        write_png(self.face)
        write_png(self.top)

        conn = db.connect(self.cfg)
        task = db.insert_task(
            conn,
            task_key="task-1",
            project="p",
            sku="s",
            model_path=str(self.model),
            model_hash="m",
            face_path=str(self.face),
            face_hash="f",
            clothing_paths=[str(self.top)],
            clothing_hashes=["c"],
            face_paths=[str(self.face)],
            task_type=TOP,
        )
        self.tid = task["id"]
        self.conn = conn
        self.set_prompt(skip_face=False)
        self.run_dir = self.base / "batch"
        write_png(self.run_dir / "artifacts" / f"task_{self.tid}" / "variantB.png")
        self.out_dir = self.base / "final"
        self.model_file = self.base / "inswapper.onnx"
        self.model_file.write_bytes(b"x")

    def tearDown(self):
        self.conn.close()
        self.td.cleanup()

    def set_prompt(self, skip_face: bool):
        plan = [
            {"index": 1, "path": str(self.model), "kind": "model", "label": "底图"},
            {"index": 2, "path": str(self.face), "kind": "face", "label": "目标人脸"},
            {"index": 3, "path": str(self.top), "kind": "overall", "label": "上装"},
        ]
        self.conn.execute(
            "UPDATE tasks SET prompt_json=? WHERE id=?",
            (json.dumps({
                "reference_plan": plan,
                "garment_keywords": {},
                "length_hint": {},
                "skip_face": skip_face,
            }), self.tid),
        )
        self.conn.commit()

    def run_main(self, qc_mock):
        argv = [
            "finalize_with_inswapper.py",
            "--config", str(self.base / "config.json"),
            "--run-dir", str(self.run_dir),
            "--out-dir", str(self.out_dir),
            "--ids", str(self.tid),
            "--model", str(self.model_file),
        ]
        # load_config needs a real config JSON; write a minimal one pointing at cfg.db_path.
        (self.base / "config.json").write_text(json.dumps({
            "root": str(self.base / "素材"),
            "run_dir": str(self.base / "run"),
            "image_model": "gemini-3-pro-image",
            "llm_model": "gemini-3-pro",
            "request_timeout_seconds": 30,
            "face_defer": True,
        }), encoding="utf-8")
        patches = [
            patch.object(finalize, "FaceAnalysis", FakeApp),
            patch.object(finalize, "MIN_MODEL_BYTES", 0),
            patch.object(finalize, "get_model", lambda *a, **k: FakeSwapper()),
            patch.object(finalize, "load_bgr",
                         lambda p: np.zeros((64, 64, 3), dtype=np.uint8)),
            patch.object(finalize, "faces_any", lambda app, img: [object()]),
            patch.object(finalize, "pick_face", lambda faces: object()),
            patch.object(finalize, "_metrics",
                         lambda app, dst, target, orig: {"sim_target": 0.9}),
            patch.object(finalize, "_load_yaws", lambda d: {self.tid: 0.0}),
            patch.object(finalize, "run_pilot_qc", qc_mock),
            patch("sys.argv", argv),
        ]
        with ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            return finalize.main()

    def test_face_task_runs_one_qc(self):
        qc_mock = MagicMock(
            return_value=(pass_qc(), api88.ApiResult(state="succeeded")),
        )
        code = self.run_main(qc_mock)
        self.assertEqual(code, 0)
        self.assertEqual(qc_mock.call_count, 1)
        summary = json.loads((self.out_dir / "summary.json").read_text())
        self.assertEqual(summary["results"][0]["status"], "pass")
        self.assertTrue((self.out_dir / f"task_{self.tid}" / "final.jpg").is_file())

    def test_qc_uses_model_from_result(self):
        qc_mock = MagicMock(return_value=(
            pass_qc(), api88.ApiResult(state="succeeded", model="fallback-llm"),
        ))
        code = self.run_main(qc_mock)
        self.assertEqual(code, 0)
        self.assertEqual(qc_mock.call_count, 1)
        summary = json.loads((self.out_dir / "summary.json").read_text())
        self.assertEqual(summary["results"][0]["status"], "pass")
        self.assertEqual(summary["results"][0]["qc_model"], "fallback-llm")

    def test_qc_unknown_marks_task(self):
        qc_mock = MagicMock(return_value=(
            None, api88.ApiResult(state="unknown", error="timeout"),
        ))
        code = self.run_main(qc_mock)
        self.assertEqual(code, 0)
        self.assertEqual(qc_mock.call_count, 1)
        summary = json.loads((self.out_dir / "summary.json").read_text())
        self.assertEqual(summary["results"][0]["status"], "qc_unknown")

    def test_skip_face_does_not_rerun_qc(self):
        self.set_prompt(skip_face=True)
        qc_mock = MagicMock()
        code = self.run_main(qc_mock)
        self.assertEqual(code, 0)
        qc_mock.assert_not_called()
        summary = json.loads((self.out_dir / "summary.json").read_text())
        self.assertEqual(summary["results"][0]["status"], "skip_face")


if __name__ == "__main__":
    unittest.main()
