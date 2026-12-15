import json
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from helpers import make_cfg, write_png

from app import api88, db
from app.qc import QC_ITEMS
from app.roles import TOP
import scripts.run_front_only_batch as batch


def pass_qc():
    return {
        "items": {
            name: {"verdict": "pass", "severity": 1, "reason": "", "evidence": ""}
            for name in QC_ITEMS
        }
    }


class DeferBatchTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.cfg = make_cfg(self.base, try_variant_a=False, face_defer=True)
        self.pcfg = replace(
            self.cfg,
            db_path=self.base / "pilot.db",
            artifacts_dir=self.base / "pilot_artifacts",
            cache_dir=self.base / "pilot_cache",
            logs_dir=self.base / "pilot_logs",
        )
        self.pcfg.ensure_dirs()
        db.init_db(self.cfg)
        db.init_db(self.pcfg)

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
        plan = [
            {"index": 1, "path": str(self.model), "kind": "model", "label": "底图"},
            {"index": 2, "path": str(self.face), "kind": "face", "label": "目标人脸"},
            {"index": 3, "path": str(self.top), "kind": "overall", "label": "上装"},
        ]
        conn.execute(
            "UPDATE tasks SET prompt_json=? WHERE id=?",
            (json.dumps({
                "reference_plan": plan,
                "garment_keywords": {},
                "length_hint": {},
                "skip_face": False,
                "face_view": "正面",
            }), task["id"]),
        )
        conn.commit()
        conn.close()
        self.tid = task["id"]
        self.out = self.base / "out"

    def tearDown(self):
        self.td.cleanup()

    def _run(self, pcfg):
        return batch.process(
            self.cfg, pcfg, self.tid, self.out, False, False, (), False,
        )

    def test_swap_adds_background_block_for_face_positions(self):
        for face_first, model_fig in ((False, "图1"), (True, "图2")):
            captured = {}

            def fake_body(cfg, model, text, paths, **kwargs):
                captured["text"] = text
                captured["paths"] = paths
                return {"model": model, "messages": []}

            result = api88.ApiResult(state="succeeded", image=b"img", ext="png")
            out_path = self.base / f"swap_{face_first}.png"
            with patch.object(batch, "build_chat_body", side_effect=fake_body), \
                 patch.object(batch.api88, "paid_chat", return_value=result):
                out, call = batch._swap(
                    None, self.cfg, {"id": 1}, str(self.model), self.face,
                    out_path, "SHORT", "test_swap", face_first=face_first,
                )
            self.assertIsNotNone(out)
            self.assertEqual(call.state, "succeeded")
            self.assertIn("# 背景保持（换脸阶段）", captured["text"])
            self.assertIn(f"{model_fig} 是原始底图", captured["text"])

    @patch.object(batch, "run_variant_generate")
    @patch.object(batch, "run_pilot_qc")
    @patch.object(batch, "_swap")
    def test_defer_skips_b1_c_and_qc(self, swap, qc, gen):
        def fake_gen(conn, cfg, task, prompt, plan, out_path, stage, **kwargs):
            write_png(Path(out_path))
            return Path(out_path), api88.ApiResult(state="succeeded")

        gen.side_effect = fake_gen
        result = self._run(self.pcfg)

        self.assertEqual(result["status"], "B_generated")
        swap.assert_not_called()
        qc.assert_not_called()
        self.assertEqual(gen.call_count, 1)
        args, kwargs = gen.call_args
        self.assertEqual(kwargs.get("stage"), "batch_b")
        self.assertFalse(kwargs.get("preserve_face"))
        plan = args[4]
        self.assertEqual(plan[0]["kind"], "face")
        self.assertEqual(plan[1]["kind"], "model")
        self.assertEqual(plan[1]["path"], str(self.model))
        task_dir = self.out / "artifacts" / f"task_{self.tid}"
        self.assertFalse((task_dir / "post_swap.png").exists())
        self.assertFalse((task_dir / "variantB_qc.json").exists())

    @patch.object(batch, "run_variant_generate")
    @patch.object(batch, "run_pilot_qc")
    @patch.object(batch, "_swap")
    def test_defer_resume_uses_existing_b(self, swap, qc, gen):
        task_dir = self.out / "artifacts" / f"task_{self.tid}"
        write_png(task_dir / "variantB.png")
        result = self._run(self.pcfg)

        self.assertEqual(result["status"], "B_generated")
        gen.assert_not_called()
        swap.assert_not_called()
        qc.assert_not_called()

    @patch.object(batch, "run_variant_generate")
    @patch.object(batch, "run_pilot_qc")
    @patch.object(batch, "qc_swapped_base")
    @patch.object(batch, "_swap")
    def test_non_defer_still_runs_b1_and_b_clean(self, swap, swap_qc, qc, gen):
        def fake_swap(conn, cfg, task, base, synth, out_path, prompt, stage,
                      face_first=False):
            write_png(Path(out_path))
            return Path(out_path), api88.ApiResult(state="succeeded")

        def fake_gen(conn, cfg, task, prompt, plan, out_path, stage, **kwargs):
            write_png(Path(out_path))
            return Path(out_path), api88.ApiResult(state="succeeded")

        swap.side_effect = fake_swap
        swap_qc.return_value = ({"face_is_target": "pass"},
                                api88.ApiResult(state="succeeded"))
        qc.return_value = (pass_qc(), api88.ApiResult(state="succeeded"))
        gen.side_effect = fake_gen

        pcfg = replace(self.pcfg, face_defer=False)
        result = self._run(pcfg)

        self.assertEqual(result["status"], "B_clean")
        self.assertEqual(swap.call_count, 1)
        self.assertEqual(swap_qc.call_count, 1)
        self.assertEqual(qc.call_count, 1)
        self.assertTrue(swap.call_args.args[7] == "batch_swap_short")
        self.assertTrue(gen.call_args.kwargs.get("preserve_face"))


if __name__ == "__main__":
    unittest.main()
