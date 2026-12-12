import json
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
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


class FakeGpenSession:
    def get_inputs(self):
        return [SimpleNamespace(name="input", shape=(1, 3, 256, 256))]

    def get_outputs(self):
        return [SimpleNamespace(shape=(1, 3, 256, 256))]

    def run(self, output_names, feed):
        return [np.ones((1, 3, 256, 256), dtype=np.float32)]


class FakeFace:
    def __init__(self):
        self.bbox = np.array([16.0, 16.0, 48.0, 48.0], dtype=np.float32)
        self.kps = np.array([
            [24.0, 24.0], [44.0, 24.0], [34.0, 33.0],
            [26.0, 42.0], [42.0, 42.0],
        ], dtype=np.float32)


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
        self.detected_face = FakeFace()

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

    def run_main(self, qc_mock, extra_args=(), extra_patches=()):
        argv = [
            "finalize_with_inswapper.py",
            "--config", str(self.base / "config.json"),
            "--run-dir", str(self.run_dir),
            "--out-dir", str(self.out_dir),
            "--ids", str(self.tid),
            "--model", str(self.model_file),
            *extra_args,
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
            patch.object(finalize, "faces_any", lambda app, img: [self.detected_face]),
            patch.object(finalize, "pick_face", lambda faces: faces[0]),
            patch.object(finalize, "_metrics",
                         lambda app, dst, target, orig: {"sim_target": 0.9}),
            patch.object(finalize, "_load_yaws", lambda d: {self.tid: 0.0}),
            patch.object(finalize, "run_pilot_qc", qc_mock),
            patch("sys.argv", argv),
            *extra_patches,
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

    def test_default_sharpen_is_light(self):
        qc_mock = MagicMock(
            return_value=(pass_qc(), api88.ApiResult(state="succeeded")),
        )
        code = self.run_main(qc_mock)
        self.assertEqual(code, 0)
        summary = json.loads((self.out_dir / "summary.json").read_text())
        self.assertEqual(summary["sharpen"], "light")
        self.assertEqual(summary["gpen"], "off")
        self.assertEqual(summary["results"][0]["sharpen"], "light")

    def test_sharpen_can_be_disabled(self):
        qc_mock = MagicMock(
            return_value=(pass_qc(), api88.ApiResult(state="succeeded")),
        )
        code = self.run_main(qc_mock, extra_args=("--sharpen", "off"))
        self.assertEqual(code, 0)
        summary = json.loads((self.out_dir / "summary.json").read_text())
        self.assertEqual(summary["results"][0]["sharpen"], "off")

    def test_gpen_missing_model_fails_fast(self):
        qc_mock = MagicMock()
        code = self.run_main(
            qc_mock,
            extra_args=(
                "--gpen",
                "--gpen-model", str(self.base / "missing.onnx"),
            ),
        )
        self.assertEqual(code, 2)
        qc_mock.assert_not_called()
        self.assertFalse(self.out_dir.exists())

    def test_gpen_runs_before_sharpen(self):
        calls = []

        def fake_gpen(*args):
            calls.append("gpen")
            return args[0]

        def fake_sharpen(*args):
            calls.append("sharpen")
            return args[0]

        gpen_model = self.base / "gpen.onnx"
        gpen_model.write_bytes(b"x")
        qc_mock = MagicMock(
            return_value=(pass_qc(), api88.ApiResult(state="succeeded")),
        )
        code = self.run_main(
            qc_mock,
            extra_args=("--gpen", "--gpen-model", str(gpen_model)),
            extra_patches=(
                patch.object(finalize, "MIN_GPEN_BYTES", 0),
                patch.object(finalize, "load_gpen_session", lambda p: object()),
                patch.object(finalize, "gpen_face", fake_gpen),
                patch.object(finalize, "sharpen_face", fake_sharpen),
            ),
        )
        self.assertEqual(code, 0)
        self.assertEqual(calls, ["gpen", "sharpen"])
        summary = json.loads((self.out_dir / "summary.json").read_text())
        self.assertEqual(summary["results"][0]["gpen"], 50)

    def test_gpen_prepare_channel_order(self):
        crop = np.zeros((256, 256, 3), dtype=np.uint8)
        crop[:, :, 0] = 255  # BGR 蓝色
        out = finalize._gpen_prepare(crop)
        self.assertEqual(out.shape, (1, 3, 256, 256))
        self.assertAlmostEqual(float(out[0, 0, 0, 0]), -1.0)
        self.assertAlmostEqual(float(out[0, 2, 0, 0]), 1.0)

    def test_gpen_normalize_channel_order(self):
        out = np.zeros((1, 3, 2, 2), dtype=np.float32)
        out[0, 0] = 1.0    # R
        out[0, 2] = -1.0   # B
        bgr = finalize._gpen_normalize(out)
        self.assertEqual(bgr.shape, (2, 2, 3))
        self.assertEqual(int(bgr[0, 0, 0]), 0)
        self.assertEqual(int(bgr[0, 0, 2]), 255)

    def test_gpen_mask_center_and_edge(self):
        mask = finalize._gpen_mask(256)
        self.assertEqual(mask.shape, (256, 256))
        self.assertGreater(float(mask[128, 128]), 0.99)
        self.assertLess(float(mask[0, 0]), 0.01)

    def test_gpen_face_blends_half(self):
        img = np.full((64, 64, 3), 40, dtype=np.uint8)
        out = finalize.gpen_face(img, self.detected_face, FakeGpenSession())
        self.assertGreater(int(out[32, 32, 0]), 100)
        self.assertEqual(int(out[0, 0, 0]), 40)
        self.assertIs(
            finalize.gpen_face(
                img, self.detected_face, FakeGpenSession(), blend=0,
            ),
            img,
        )

    def test_check_gpen_session_rejects_wrong_shape(self):
        bad = SimpleNamespace(
            get_inputs=lambda: [SimpleNamespace(shape=(1, 3, 512, 512))],
            get_outputs=lambda: [SimpleNamespace(shape=(1, 3, 256, 256))],
        )
        with self.assertRaises(ValueError):
            finalize._check_gpen_session(bad)

    def test_load_gpen_session_uses_cpu(self):
        with patch("onnxruntime.InferenceSession",
                   return_value=FakeGpenSession()) as ctor:
            finalize.load_gpen_session(Path("gpen.onnx"))
        ctor.assert_called_once_with(
            "gpen.onnx", providers=["CPUExecutionProvider"],
        )


if __name__ == "__main__":
    unittest.main()
