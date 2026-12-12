from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from scripts.confirm_workflow import confirmed_images, parse_second


class ConfirmWorkflowTest(unittest.TestCase):
    def test_confirmed_images_handles_processed_variants(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "AI成品" / "确认图"
            root.mkdir(parents=True)
            for name in ("1_AI.jpg", "1_AI_已处理_去水印.jpg", "2_AI.jpg"):
                (root / name).write_bytes(b"x")
            images = confirmed_images(Path(td))
            self.assertEqual(
                [p.name for p in images],
                ["1_AI_已处理_去水印.jpg", "2_AI.jpg"],
            )

    def test_second_supports_watermark_and_local_face_swap(self):
        parsed = parse_second("1_AI_去水印.jpg")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[1], ["去水印"])

        parsed = parse_second("1_AI_换人脸.jpg")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[1], ["换人脸"])

    def test_second_supports_both_actions(self):
        parsed = parse_second("1_AI_去水印_换人脸.jpg")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[1], ["去水印", "换人脸"])


if __name__ == "__main__":
    unittest.main()
