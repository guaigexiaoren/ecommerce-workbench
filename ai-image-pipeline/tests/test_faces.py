import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import make_cfg, write_png
from test_oneshot import make_task

from app import api88
from app.faces import keep_glasses_no_swap, select_generation_face


def make_face_task(td):
    task = make_task(faces=5)
    model = Path(td) / "model.png"
    write_png(model, 80, 120)
    faces = []
    names = ["正面.png", "左侧45.png", "右侧45.png", "左侧.png", "右侧.png"]
    for name in names:
        path = Path(td) / name
        write_png(path, 80, 80)
        faces.append(str(path))
    task["model_path"] = str(model)
    task["face_paths"] = json.dumps(faces)
    task["face_path"] = faces[0]
    return task, faces


class FaceSelectTest(unittest.TestCase):
    def _run(self, td, text, state="succeeded"):
        cfg = make_cfg(Path(td))
        cfg.prompt_mode = "ai"
        task, faces = make_face_task(td)
        with patch("app.faces.build_chat_body", return_value={"messages": []}), \
                patch("app.faces.api88.paid_chat",
                      return_value=api88.ApiResult(state=state, text=text)):
            result = select_generation_face(None, cfg, task)
        return result, faces

    def test_selects_matching_angle(self):
        with tempfile.TemporaryDirectory() as td:
            text = json.dumps({
                "face_visible": True, "model_face_view": "左侧",
                "best_face_index": 5, "confidence": "high", "reason": "侧脸",
                "background_description": "浅米色墙面，木地板，左上方柔光。",
            }, ensure_ascii=False)
            result, faces = self._run(td, text)
            self.assertTrue(result["visible"])
            self.assertEqual(result["path"], faces[3])
            self.assertEqual(result["view"], "左侧")
            self.assertEqual(
                result["background_description"],
                "浅米色墙面，木地板，左上方柔光。",
            )

    def test_face_not_visible(self):
        with tempfile.TemporaryDirectory() as td:
            text = json.dumps({
                "face_visible": False, "model_face_view": "遮挡",
                "best_face_index": 2, "confidence": "high", "reason": "手机挡住",
            }, ensure_ascii=False)
            result, _ = self._run(td, text)
            self.assertFalse(result["visible"])
            self.assertIn("手机", result["reason"])

    def test_visible_but_not_swappable(self):
        with tempfile.TemporaryDirectory() as td:
            text = json.dumps({
                "face_visible": True, "face_swappable": False,
                "model_face_view": "低头", "best_face_index": 2,
                "confidence": "high", "reason": "低头看不到正脸",
            }, ensure_ascii=False)
            result, _ = self._run(td, text)
            self.assertTrue(result["visible"])
            self.assertFalse(result["swappable"])

    def test_sunglasses_allow_swap(self):
        with tempfile.TemporaryDirectory() as td:
            text = json.dumps({
                "face_visible": True, "face_swappable": False,
                "glasses": "sunglasses", "eyes_visible": False,
                "model_face_view": "正面", "best_face_index": 2,
                "confidence": "high", "reason": "戴墨镜",
            }, ensure_ascii=False)
            result, _ = self._run(td, text)
            self.assertTrue(result["visible"])
            self.assertTrue(result["swappable"])
            self.assertFalse(keep_glasses_no_swap(result))

    def test_eyeglasses_still_keep_without_swap(self):
        with tempfile.TemporaryDirectory() as td:
            text = json.dumps({
                "face_visible": True, "face_swappable": True,
                "glasses": "eyeglasses", "eyes_visible": True,
                "model_face_view": "正面", "best_face_index": 2,
                "confidence": "high", "reason": "普通眼镜",
            }, ensure_ascii=False)
            result, _ = self._run(td, text)
            self.assertTrue(keep_glasses_no_swap(result))

    def test_eyes_not_visible_without_glasses_keeps_without_swap(self):
        with tempfile.TemporaryDirectory() as td:
            text = json.dumps({
                "face_visible": True, "face_swappable": True,
                "glasses": "none", "eyes_visible": False,
                "model_face_view": "正面", "best_face_index": 2,
                "confidence": "high", "reason": "头发遮眼",
            }, ensure_ascii=False)
            result, _ = self._run(td, text)
            self.assertTrue(keep_glasses_no_swap(result))

    def test_unknown_glasses_reason_sunglasses_allows_swap(self):
        with tempfile.TemporaryDirectory() as td:
            text = json.dumps({
                "face_visible": True, "face_swappable": False,
                "glasses": "unknown", "eyes_visible": False,
                "model_face_view": "正面", "best_face_index": 2,
                "confidence": "high", "reason": "戴墨镜，镜片很黑",
            }, ensure_ascii=False)
            result, _ = self._run(td, text)
            self.assertEqual(result["glasses"], "sunglasses")
            self.assertTrue(result["swappable"])
            self.assertFalse(keep_glasses_no_swap(result))

    def test_bad_index_falls_back_to_front(self):
        with tempfile.TemporaryDirectory() as td:
            text = json.dumps({
                "face_visible": True, "model_face_view": "正面",
                "best_face_index": 99, "confidence": "low", "reason": "",
            })
            result, faces = self._run(td, text)
            self.assertTrue(result["visible"])
            self.assertEqual(result["path"], faces[0])
            self.assertTrue(result["warning"])

    def test_api_failure_falls_back_to_front(self):
        with tempfile.TemporaryDirectory() as td:
            result, faces = self._run(td, "", state="failed_known")
            self.assertTrue(result["visible"])
            self.assertEqual(result["path"], faces[0])
            self.assertTrue(result["warning"])
            self.assertEqual(result["background_description"], "")

    def test_template_mode_skips_api(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            cfg.prompt_mode = "template"
            task, faces = make_face_task(td)
            with patch("app.faces.api88.paid_chat") as paid:
                result = select_generation_face(None, cfg, task)
            paid.assert_not_called()
            self.assertEqual(result["path"], faces[0])


if __name__ == "__main__":
    unittest.main()
