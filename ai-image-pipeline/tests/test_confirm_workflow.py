from __future__ import annotations

import unittest

from scripts.confirm_workflow import parse_second


class ConfirmWorkflowTest(unittest.TestCase):
    def test_second_only_supports_watermark(self):
        parsed = parse_second("1_AI_去水印.jpg")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[1], ["去水印"])

    def test_legacy_face_swap_is_not_an_action(self):
        parsed = parse_second("1_AI_换人脸.jpg")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[1], [])


if __name__ == "__main__":
    unittest.main()
