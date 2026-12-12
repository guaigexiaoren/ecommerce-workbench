from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from scripts.confirm_workflow import _psd_job, confirmed_images, parse_second


class ConfirmWorkflowTest(unittest.TestCase):
    def test_psd_job_writes_ascii_jsx_for_chinese_path(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "AI作图" / "详情页"
            work = root / "工作目录"
            work.mkdir(parents=True)
            jsx = root / "模板.jsx"
            jsx.write_text(
                'var params = readJson($.getenv("PSD_PARAMS"));\n',
                encoding="utf-8",
            )

            job = _psd_job(jsx, {"out": "成品.psd"}, work)

            text = job.read_text(encoding="ascii")
            match = re.search(r'readJson\(("(?:[^"\\]|\\.)*")\)', text)
            self.assertIsNotNone(match)
            self.assertEqual(
                json.loads(match.group(1)),
                str((work / "params.json").resolve()),
            )
            params = json.loads((work / "params.json").read_text(encoding="utf-8"))
            self.assertEqual(params["out"], "成品.psd")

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
