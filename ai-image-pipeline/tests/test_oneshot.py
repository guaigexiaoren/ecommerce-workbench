import json
import tempfile
import unittest
from pathlib import Path

from helpers import make_cfg

from app.oneshot import (
    FRAMING_FULL, FRAMING_LOWER, FRAMING_THREE_QUARTER, FRAMING_UNKNOWN, FRAMING_UPPER,
    build_one_shot_prompt, build_reference_plan,
)
from app.roles import BOTTOM, SET, TOP


def make_task(task_type=TOP, faces=4, details=5):
    roles = [
        {"task_type": task_type, "part": TOP, "group": "整体", "role": "正面", "path": "/x/top-front.png", "sha256": "h1"},
        {"task_type": task_type, "part": TOP, "group": "整体", "role": "背面", "path": "/x/top-back.png", "sha256": "h2"},
    ]
    for name in ("领口", "袖口", "口袋", "拉链", "图案", "面料")[:details]:
        roles.append({
            "task_type": task_type, "part": TOP, "group": "细节", "role": name,
            "path": f"/x/{name}.png", "sha256": f"d{name}",
        })
    if task_type == SET:
        roles.extend([
            {"task_type": task_type, "part": BOTTOM, "group": "整体", "role": "正面", "path": "/x/bot-front.png", "sha256": "b1"},
            {"task_type": task_type, "part": BOTTOM, "group": "整体", "role": "背面", "path": "/x/bot-back.png", "sha256": "b2"},
        ])
    face_paths = [f"/x/face{i}.png" for i in range(1, faces + 1)]
    return {
        "id": 1, "attempt": 0, "task_type": task_type,
        "model_path": "/x/model.png",
        "clothing_roles": json.dumps(roles, ensure_ascii=False),
        "face_paths": json.dumps(face_paths),
        "face_path": face_paths[0] if face_paths else "",
    }


class OneShotTest(unittest.TestCase):
    def test_plan_order_model_face_clothing(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            task = make_task()
            plan = build_reference_plan(cfg, task)
            self.assertTrue(plan)
            kinds = [x["kind"] for x in plan]
            self.assertEqual(kinds[:2], ["model", "face"])
            self.assertEqual(kinds[2:4], ["overall", "overall"])
            self.assertEqual([x for x in kinds if x == "face"], ["face"])
            self.assertEqual(plan[1]["path"], "/x/face1.png")
            self.assertLessEqual(len(plan), cfg.max_one_shot_refs)

    def test_plan_uses_selected_face(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            task = make_task(faces=7)
            plan = build_reference_plan(cfg, task, generation_face="/x/face4.png", face_view="左侧")
            faces = [x for x in plan if x["kind"] == "face"]
            self.assertEqual(len(faces), 1)
            self.assertEqual(faces[0]["path"], "/x/face4.png")
            self.assertIn("左侧", faces[0]["label"])
            self.assertLessEqual(len(plan), 14)

    def test_prompt_contains_task_keywords_and_length(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            task = make_task()
            plan = build_reference_plan(cfg, task)
            analysis = {
                "garment_keywords": {
                    "top": {"category": "短款外套", "colors": ["黑色"], "collar": "圆领包边"},
                    "bottom": {},
                },
                "length_hint": {"top": {"length": "至臀下"}, "bottom": {}},
            }
            prompt = build_one_shot_prompt(task, plan, analysis)
            self.assertIn("上装", prompt)
            self.assertIn("短款外套", prompt)
            self.assertIn("至臀下", prompt)
            self.assertIn("图1 = 底图", prompt)
            self.assertIn("图2 = 目标人脸", prompt)
            self.assertIn("图3 = 上装正面白底图", prompt)

    def test_prompt_never_asks_for_full_body_photo(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            for framing in (
                FRAMING_FULL, FRAMING_THREE_QUARTER, FRAMING_UPPER,
                FRAMING_LOWER, FRAMING_UNKNOWN,
            ):
                task = make_task(task_type=SET)
                plan = build_reference_plan(cfg, task, model_framing=framing)
                prompt = build_one_shot_prompt(
                    task, plan, {"garment_keywords": {}, "length_hint": {}}
                )
                self.assertNotIn("全身照", prompt, framing)
                self.assertIn("构图/裁切", prompt, framing)

    def test_lower_body_set_keeps_only_bottom_refs(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            task = make_task(task_type=SET)
            roles = json.loads(task["clothing_roles"])
            roles.append({
                "task_type": SET, "part": SET, "group": "上身效果", "role": "上身效果",
                "path": "/x/worn.png", "sha256": "w1",
            })
            task["clothing_roles"] = json.dumps(roles, ensure_ascii=False)
            plan = build_reference_plan(cfg, task, model_framing=FRAMING_LOWER)
            paths = [x["path"] for x in plan]
            self.assertEqual(plan[0]["model_framing"], FRAMING_LOWER)
            self.assertNotIn("/x/top-front.png", paths)
            self.assertNotIn("/x/top-back.png", paths)
            self.assertNotIn("/x/worn.png", paths)
            self.assertIn("/x/bot-front.png", paths)
            prompt = build_one_shot_prompt(
                task, plan, {"garment_keywords": {}, "length_hint": {}}
            )
            self.assertIn("构图/裁切", prompt)
            self.assertNotIn("全身照", prompt)
            self.assertIn("严禁补画上装", prompt)
            self.assertIn("图1 未展示上装区域", prompt)

    def test_upper_body_set_keeps_only_top_refs(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            task = make_task(task_type=SET)
            plan = build_reference_plan(cfg, task, model_framing=FRAMING_UPPER)
            paths = [x["path"] for x in plan]
            self.assertIn("/x/top-front.png", paths)
            self.assertNotIn("/x/bot-front.png", paths)
            self.assertNotIn("/x/bot-back.png", paths)
            prompt = build_one_shot_prompt(
                task, plan, {"garment_keywords": {}, "length_hint": {}}
            )
            self.assertIn("构图/裁切", prompt)
            self.assertNotIn("全身照", prompt)
            self.assertIn("腰以下", prompt)

    def test_full_body_keeps_worn_and_both_parts(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            task = make_task(task_type=SET)
            roles = json.loads(task["clothing_roles"])
            roles.append({
                "task_type": SET, "part": SET, "group": "上身效果", "role": "上身效果",
                "path": "/x/worn.png", "sha256": "w1",
            })
            task["clothing_roles"] = json.dumps(roles, ensure_ascii=False)
            plan = build_reference_plan(cfg, task, model_framing=FRAMING_FULL)
            paths = [x["path"] for x in plan]
            self.assertIn("/x/top-front.png", paths)
            self.assertIn("/x/bot-front.png", paths)
            self.assertIn("/x/worn.png", paths)

    def test_whole_effect_goes_to_extra_refs(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            task = make_task()
            roles = json.loads(task["clothing_roles"])
            roles.append({
                "task_type": TOP, "part": TOP, "group": "上身效果", "role": "上身效果",
                "path": "/x/top-worn.png", "sha256": "w1",
            })
            task["clothing_roles"] = json.dumps(roles, ensure_ascii=False)
            plan = build_reference_plan(cfg, task)
            overall = [x for x in plan if x["kind"] == "overall"]
            extras = [x for x in plan if x["kind"] == "overall_extra"]
            self.assertEqual([x["path"] for x in overall], ["/x/top-front.png", "/x/top-back.png"])
            self.assertEqual([x["path"] for x in extras], ["/x/top-worn.png"])
            self.assertIn("上身效果", extras[0]["label"])

    def test_plan_and_prompt_skip_face(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            task = make_task(faces=0)
            plan = build_reference_plan(cfg, task, skip_face=True)
            self.assertTrue(plan)
            self.assertEqual([x for x in plan if x["kind"] == "face"], [])
            self.assertEqual(plan[1]["kind"], "overall")
            self.assertEqual(plan[1]["label"], "上装正面白底图")
            prompt = build_one_shot_prompt(task, plan, {"garment_keywords": {}, "length_hint": {}}, skip_face=True)
            self.assertIn("本次不需要换脸", prompt)
            self.assertIn("图2 = 上装正面白底图", prompt)
            self.assertNotIn("目标人脸", prompt)

    def test_set_details_include_both_parts(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            task = make_task(task_type=SET, details=5)
            roles = json.loads(task["clothing_roles"])
            for name in ("腰头", "裤脚", "裆部", "侧缝", "后袋"):
                roles.append({
                    "task_type": SET, "part": BOTTOM, "group": "细节", "role": name,
                    "path": f"/x/bottom-{name}.png", "sha256": f"b{name}",
                })
            task["clothing_roles"] = json.dumps(roles, ensure_ascii=False)
            plan = build_reference_plan(cfg, task)
            detail_parts = {x["part"] for x in plan if x["kind"] == "detail"}
            self.assertEqual(detail_parts, {TOP, BOTTOM})

    def test_set_prompt_mentions_both_parts(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            task = make_task(task_type=SET)
            plan = build_reference_plan(cfg, task)
            prompt = build_one_shot_prompt(task, plan, {"garment_keywords": {}, "length_hint": {}})
            self.assertIn("上装和下装", prompt)


if __name__ == "__main__":
    unittest.main()
