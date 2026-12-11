from __future__ import annotations

import unittest

from scripts.confirm_workflow import parse_second


class ConfirmWorkflowTest(unittest.TestCase):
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
