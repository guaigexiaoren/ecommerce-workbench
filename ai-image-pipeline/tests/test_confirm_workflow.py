from __future__ import annotations

import json
import re
import tempfile
import unittest
from pathlib import Path

from PIL import Image

from scripts.confirm_workflow import (
    _fit_junjun_copy,
    _insert_white_rows,
    _psd_job,
    _render_junjun_info,
    _size_chart_height,
    _stack_size_images,
    confirmed_images,
    parse_second,
    shift_y,
)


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

    def test_stack_size_images(self):
        top = Image.new("RGB", (100, 60), (255, 0, 0))
        bottom = Image.new("RGB", (80, 60), (0, 0, 255))
        out = _stack_size_images([top, bottom], gap=12)
        self.assertEqual(out.size, (100, 132))
        self.assertEqual(out.getpixel((10, 10)), (255, 0, 0))
        self.assertEqual(out.getpixel((10, 80)), (0, 0, 255))

    def test_size_chart_height_fits_width_and_caps(self):
        self.assertEqual(_size_chart_height((1125, 1416)), 1668)
        self.assertEqual(_size_chart_height((1125, 612)), 721)
        self.assertEqual(_size_chart_height((1125, 702), slot_width=1460, min_height=853), 911)
        self.assertEqual(_size_chart_height((2000, 600)), 483)
        self.assertEqual(_size_chart_height((300, 3000)), 1800)

    def test_insert_white_rows(self):
        im = Image.new("RGB", (2, 4), (0, 0, 0))
        im.paste((255, 0, 0), (0, 0, 2, 2))
        im.paste((0, 255, 0), (0, 2, 2, 4))
        out = _insert_white_rows(im, 2, 3)
        self.assertEqual(out.size, (2, 7))
        self.assertEqual(out.getpixel((0, 1)), (255, 0, 0))
        self.assertEqual(out.getpixel((0, 2)), (255, 255, 255))
        self.assertEqual(out.getpixel((0, 4)), (255, 255, 255))
        self.assertEqual(out.getpixel((0, 5)), (0, 255, 0))

    def test_shift_y_applies_extension_once(self):
        cuts = [(4000, 4500)]
        self.assertEqual(shift_y(5000, cuts, 3568, 100), 4600)
        self.assertEqual(shift_y(3000, cuts, 3568, 100), 3000)
        self.assertEqual(shift_y(5000, cuts), 4500)

    @unittest.skipUnless(
        Path("/Library/Fonts/AlibabaPuHuiTi-3-65-Medium.ttf").is_file(),
        "Alibaba PuHuiTi font not installed",
    )
    def test_junjun_copy_and_info_render(self):
        copy = "高腰三角标羊毛阔腿裤\n秋冬温柔氛围感白裤！甄选软糯羊毛质感面料"
        wrapped, size = _fit_junjun_copy(copy, start_size=44)
        self.assertLessEqual(size, 44)
        self.assertTrue(wrapped)

        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "信息图.jpg"
            _render_junjun_info("【 颜色 】: 黑色\n【 尺码选择 】: S M L", out)
            with Image.open(out) as im:
                self.assertEqual(im.size, (1460, 853))
                self.assertNotEqual(im.convert("L").getextrema()[0], 255)

    def test_junjun_size_chart_width(self):
        self.assertEqual(
            _size_chart_height((1125, 1416), slot_width=1460, min_height=853),
            1800,
        )


if __name__ == "__main__":
    unittest.main()
