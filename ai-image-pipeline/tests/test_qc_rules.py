import json
import tempfile
import unittest
from pathlib import Path

from helpers import PROJECT_ROOT, make_cfg, write_png  # noqa: F401
from app.qc import (
    QC_ITEMS, _qc_reference_items, aggregate, apply_hard_checks, build_qc_text,
    parse_qc_json,
)


def make_qc(verdicts=None, blocking=None) -> dict:
    verdicts = verdicts or {}
    return {
        "items": {
            name: {
                "verdict": verdicts.get(name, "pass"),
                "severity": 1, "reason": "", "evidence": "",
            }
            for name in QC_ITEMS
        },
        "overall": "pass",
        "blocking_issues": blocking or [],
        "retry_advice": "",
    }


class QcRulesTest(unittest.TestCase):
    def test_parse_valid(self):
        qc = parse_qc_json(json.dumps(make_qc()))
        self.assertIsNotNone(qc)

    def test_parse_missing_item(self):
        data = make_qc()
        data["items"].pop("lighting")
        self.assertIsNone(parse_qc_json(json.dumps(data)))

    def test_parse_invalid_verdict(self):
        data = make_qc()
        data["items"]["background"]["verdict"] = "maybe"
        self.assertIsNone(parse_qc_json(json.dumps(data)))

    def test_aggregate(self):
        self.assertEqual(aggregate(make_qc()), "pass")
        self.assertEqual(aggregate(make_qc({"garment_details": "fail"})), "fail")
        self.assertEqual(aggregate(make_qc({"lighting": "uncertain"})), "uncertain")
        self.assertEqual(
            aggregate(make_qc({"lighting": "uncertain", "background": "fail"})), "fail"
        )

    def test_pose_only_blocks_at_severity_3(self):
        qc = make_qc({"person_identity_pose": "fail"})
        qc["items"]["person_identity_pose"]["severity"] = 1
        self.assertEqual(aggregate(qc), "pass")
        qc["items"]["person_identity_pose"]["severity"] = 2
        self.assertEqual(aggregate(qc), "pass")
        qc["items"]["person_identity_pose"]["severity"] = 3
        self.assertEqual(aggregate(qc), "fail")

    def test_blocking_issue_forces_fail(self):
        qc = make_qc(blocking=[{"item": "garment_details", "detail": "纽扣数量不对", "severity": 3}])
        checked = apply_hard_checks(qc, None, None)
        self.assertEqual(checked["items"]["garment_details"]["verdict"], "fail")
        self.assertEqual(aggregate(checked), "fail")

    def test_qc_prompt_requires_background_replica(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            task = {
                "model_path": "/tmp/model.png",
                "final_path": "/tmp/final.png",
                "face_path": "/tmp/face.png",
                "face_paths": json.dumps(["/tmp/face.png"]),
                "clothing_roles": json.dumps([]),
                "task_type": "上装",
                "prompt_json": json.dumps({"skip_face": False}),
            }
            text, _ = build_qc_text(cfg, task)
            self.assertIn("背景风格参考", text)
            self.assertIn("背景参考模特原图背景的描述重新生成", text)
            self.assertIn("允许小道具、陈设位置", text)
            self.assertNotIn("背景必须与模特原图视觉 1:1 复刻", text)

    def test_qc_references_stay_within_budget(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            roles = [
                {"part": "上装", "group": "整体", "role": f"整体{i}", "path": f"/tmp/{i}.png"}
                for i in range(20)
            ]
            task = {
                "model_path": "/tmp/model.png",
                "final_path": "/tmp/final.png",
                "face_path": "/tmp/face.png",
                "face_paths": json.dumps(["/tmp/face.png"]),
                "clothing_roles": json.dumps(roles),
                "task_type": "上装",
            }
            items = _qc_reference_items(cfg, task)
            self.assertLessEqual(len(items), cfg.max_one_shot_refs)
            self.assertEqual(items[-1][1], "final")

    def test_aspect_uses_nearest_standard_ratio(self):
        with tempfile.TemporaryDirectory() as td:
            model = Path(td) / "model.png"
            out_ok = Path(td) / "ok.png"
            out_bad = Path(td) / "bad.png"
            write_png(model, 750, 1070)       # 0.701，最接近 2:3
            write_png(out_ok, 1696, 2528)     # 0.671，就是 2:3
            write_png(out_bad, 1000, 750)     # 4:3
            ok = apply_hard_checks(make_qc(), str(out_ok), str(model))
            self.assertEqual(ok["items"]["person_identity_pose"]["verdict"], "pass")
            bad = apply_hard_checks(make_qc(), str(out_bad), str(model))
            self.assertEqual(bad["items"]["person_identity_pose"]["verdict"], "fail")
            self.assertEqual(bad["items"]["person_identity_pose"]["severity"], 3)
            self.assertEqual(aggregate(bad), "fail")


if __name__ == "__main__":
    unittest.main()
