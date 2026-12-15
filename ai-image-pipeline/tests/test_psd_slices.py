from __future__ import annotations

import contextlib
import io
import json
import struct
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from app import psd_slices, sku_groups
from scripts import confirm_workflow as cw


def _resource(rid: int, data: bytes) -> bytes:
    block = b"8BIM" + struct.pack(">H", rid) + b"\x00\x00"
    block += struct.pack(">I", len(data)) + data
    if len(data) % 2:
        block += b"\x00"
    return block


def _make_psd(path: Path, width: int, height: int,
              guides: list[tuple[float, int]]) -> Path:
    header = (
        b"8BPS" + struct.pack(">H", 1) + b"\x00" * 6
        + struct.pack(">H", 3)
        + struct.pack(">II", height, width)
        + struct.pack(">HH", 8, 3)
    )
    entry_data = b"".join(
        struct.pack(">IB", int(round(y * 32)), direction)
        for y, direction in guides
    )
    guide_data = struct.pack(">IIII", 1, 576, 576, len(guides)) + entry_data
    resources = _resource(0x408, guide_data)
    body = header + struct.pack(">I", 0)
    body += struct.pack(">I", len(resources)) + resources
    path.write_bytes(body)
    return path


class PsdSlicesTest(unittest.TestCase):
    def test_read_guides_and_bounds(self):
        with tempfile.TemporaryDirectory() as td:
            path = _make_psd(
                Path(td) / "t.psd", 800, 100,
                [
                    (25.4, 1),   # horizontal -> 25
                    (50.0, 1),
                    (50.0, 1),   # duplicate
                    (75.0, 0),   # vertical, ignored
                    (120.0, 1),  # out of canvas
                    (0.0, 1),    # edge guide ignored
                ],
            )
            self.assertEqual(psd_slices.read_psd_canvas(path), (800, 100))
            self.assertEqual(psd_slices.read_horizontal_guides(path), [25, 50])
            width, height, bounds = psd_slices.template_slice_bounds(path)
            self.assertEqual((width, height), (800, 100))
            self.assertEqual(bounds, [(0, 25), (25, 50), (50, 100)])

    def test_map_y_and_slice_bounds(self):
        self.assertEqual(psd_slices.map_y(10, [(20, 40)]), 10)
        self.assertEqual(psd_slices.map_y(20, [(20, 40)]), 20)
        self.assertEqual(psd_slices.map_y(30, [(20, 40)]), 20)
        self.assertEqual(psd_slices.map_y(40, [(20, 40)]), 20)
        self.assertEqual(psd_slices.map_y(50, [(20, 40)]), 30)
        self.assertEqual(psd_slices.map_y(60, [(20, 40)], 50, 10), 50)

        with tempfile.TemporaryDirectory() as td:
            path = _make_psd(
                Path(td) / "t.psd", 800, 100,
                [(20.0, 1), (50.0, 1), (80.0, 1)],
            )
            bounds = psd_slices.map_slice_bounds(
                path, [(20, 40)], crop_height=80
            )
            self.assertEqual(bounds, [(0, 20), (20, 30), (30, 60), (60, 80)])
            extended = psd_slices.map_slice_bounds(
                path, [], extend_y=50, extend_dy=10, crop_height=110
            )
            self.assertEqual(extended, [(0, 20), (20, 50), (50, 90), (90, 110)])

    def test_sidecar_roundtrip_and_legacy_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            jpg = Path(td) / "货号_详情页.jpg"
            self.assertIsNone(psd_slices.read_slice_sidecar(jpg))
            self.assertEqual(
                psd_slices.expected_slice_count(jpg),
                psd_slices.LEGACY_SLICE_COUNT,
            )
            bounds = [(0, 40), (40, 100)]
            psd_slices.write_slice_sidecar(jpg, "模板.psb", 800, 100, bounds)
            self.assertEqual(psd_slices.read_slice_sidecar(jpg), bounds)
            self.assertEqual(psd_slices.expected_slice_count(jpg), 2)
            sidecar = psd_slices.sidecar_path(jpg)
            sidecar.write_text(json.dumps({"height": 100, "bounds": [[0, 30], [30, 100]]}), encoding="utf-8")
            self.assertEqual(psd_slices.read_slice_sidecar(jpg), [(0, 30), (30, 100)])
            sidecar.write_text("{bad", encoding="utf-8")
            self.assertIsNone(psd_slices.read_slice_sidecar(jpg))
            sidecar.write_text(json.dumps({"height": 99, "bounds": [[0, 100]]}), encoding="utf-8")
            self.assertIsNone(psd_slices.read_slice_sidecar(jpg))

    def test_real_templates_guides(self):
        root = Path("/Volumes/AI作图/内部项目/AI 项目/固定资料库/详情页")
        langqing = root / "浪清详情页(模板).psb"
        junjun = root / "君君详情页模版.psb"
        if langqing.is_file():
            width, height, bounds = psd_slices.template_slice_bounds(langqing)
            self.assertEqual((width, height), (1440, 32054))
            self.assertEqual(len(bounds), 16)
            self.assertEqual(bounds[0], (0, 2007))
            self.assertEqual(bounds[-1], (28586, 32054))
        if junjun.is_file():
            width, height, bounds = psd_slices.template_slice_bounds(junjun)
            self.assertEqual((width, height), (1500, 33986))
            self.assertEqual(len(bounds), 17)
            self.assertEqual(bounds[0], (0, 2000))
            self.assertEqual(bounds[-1], (32739, 33986))

    def test_template_finder_and_junjun_routing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "详情页").mkdir()
            langqing = root / "详情页" / "浪清详情页(模板).psb"
            junjun = root / "详情页" / "君君详情页模版.psb"
            langqing.write_bytes(b"x")
            junjun.write_bytes(b"y")
            with patch.object(cw, "PSD_ROOT", root):
                self.assertEqual(cw._find_detail_template("浪清项目"), langqing)
                self.assertEqual(cw._find_detail_template("君君项目"), junjun)
                self.assertTrue(cw._is_junjun_detail_template(junjun))
                self.assertFalse(cw._is_junjun_detail_template(langqing))

    def test_detail_cuts_ten_model_slots(self):
        self.assertEqual(cw.detail_cuts(6, 4, 10), [])
        self.assertEqual(
            cw.detail_cuts(6, 4, 7),
            [(cw.MODEL_TOPS[7], cw.MODEL_BOTTOM)],
        )
        self.assertEqual(
            cw.detail_cuts(6, 4, 0),
            [(cw.MODEL_TOPS[0], cw.MODEL_BOTTOM)],
        )

    def test_detail_dry_run_routes_by_template_name_not_suffix(self):
        old_template = cw.DETAIL_TEMPLATE
        old_override = cw.DETAIL_TEMPLATE_OVERRIDE
        old_work = cw.WORK_ROOT
        try:
            with tempfile.TemporaryDirectory() as td:
                base = Path(td)
                for project, template_name in (
                    ("浪清项目", "浪清详情页(模板).psb"),
                    ("君君项目", "君君详情页模版.psb"),
                ):
                    source = base / project / "12.15"
                    confirm = source / "货号1" / "AI成品" / "确认图"
                    confirm.mkdir(parents=True)
                    (confirm / "1_AI.png").write_bytes(b"x")
                    template = base / template_name
                    template.write_bytes(b"x")
                    cw.DETAIL_TEMPLATE = template
                    cw.DETAIL_TEMPLATE_OVERRIDE = template
                    cw.WORK_ROOT = base / "work" / project
                    out = io.StringIO()
                    with contextlib.redirect_stdout(out):
                        cw.detail(source, None, True, False, project=project)
                    text = out.getvalue()
                    if project == "君君项目":
                        self.assertIn("首屏=1", text)
                        self.assertNotIn("白底=", text)
                    else:
                        self.assertIn("白底=", text)
                        self.assertIn("模特=0", text)
        finally:
            cw.DETAIL_TEMPLATE = old_template
            cw.DETAIL_TEMPLATE_OVERRIDE = old_override
            cw.WORK_ROOT = old_work

    def test_slice_detail_jpg_custom_bounds_and_cleanup(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            src = base / "detail.jpg"
            Image.new("RGB", (10, 30), (255, 0, 0)).save(src)
            out_dir = base / "切片"
            out_dir.mkdir()
            (out_dir / "9.jpg").write_bytes(b"old")
            count = cw.slice_detail_jpg(src, out_dir, bounds=[(0, 10), (10, 30)])
            self.assertEqual(count, 2)
            self.assertEqual(sorted(p.name for p in out_dir.glob("*.jpg")), ["1.jpg", "2.jpg"])
            with Image.open(out_dir / "1.jpg") as im:
                self.assertEqual(im.size, (10, 10))
            with Image.open(out_dir / "2.jpg") as im:
                self.assertEqual(im.size, (10, 20))

    def test_workbench_expected_slices_follow_sidecar(self):
        with tempfile.TemporaryDirectory() as td:
            sku_dir = Path(td) / "货号1"
            out_dir = sku_dir / "AI成品" / "确认图" / "详情页"
            out_dir.mkdir(parents=True)
            jpg = out_dir / "货号1_详情页.jpg"
            jpg.write_bytes(b"jpg")
            bounds = [(i * 10, (i + 1) * 10) for i in range(17)]
            psd_slices.write_slice_sidecar(jpg, "模板.psb", 100, 170, bounds)
            for i in range(1, 17):
                (out_dir / "切片").mkdir(exist_ok=True)
                (out_dir / "切片" / f"{i}.jpg").write_bytes(b"x")
            arts = sku_groups.scan_artifacts(sku_dir)
            self.assertEqual(arts["slice_expected"], 17)
            self.assertEqual(arts["slice_done"], 16)
            post = sku_groups._post_summary(arts)
            self.assertEqual(post["slices"]["expected"], 17)
            self.assertFalse(post["slices"]["complete"])
            (out_dir / "切片" / "17.jpg").write_bytes(b"x")
            arts = sku_groups.scan_artifacts(sku_dir)
            self.assertTrue(sku_groups._post_summary(arts)["slices"]["complete"])

            # 无 sidecar 的旧数据仍按 15 张判断
            jpg.unlink()
            jpg.write_bytes(b"jpg")
            psd_slices.sidecar_path(jpg).unlink()
            for p in (out_dir / "切片").glob("*.jpg"):
                if int(p.stem) > 15:
                    p.unlink()
            arts = sku_groups.scan_artifacts(sku_dir)
            self.assertEqual(arts["slice_expected"], 15)
            self.assertTrue(sku_groups._post_summary(arts)["slices"]["complete"])

    def test_ensure_bg_uses_layer_bounds_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            ratio_root = base / "主图比例"
            ratio_root.mkdir()
            (ratio_root / "1比1.psd").write_bytes(b"psd")
            out_path = base / "work" / "psd_bg" / "1比1.png"

            def fake_run(*args, **kwargs):
                out_path.parent.mkdir(parents=True, exist_ok=True)
                Image.new("RGB", (2880, 2880), (255, 255, 255)).save(out_path)
                return subprocess.CompletedProcess(args, 0, stdout="OK:352,-11,2176,2903\n", stderr="")

            with patch.object(cw, "RATIO_PSD_ROOT", ratio_root), \
                 patch.object(cw, "WORK_ROOT", base / "work"), \
                 patch.object(cw, "_run", side_effect=fake_run) as run:
                bg, rect = cw.ensure_bg("1比1")
                self.assertEqual(rect, (352, -11, 2176, 2903))
                self.assertEqual(bg, out_path)
                bg2, rect2 = cw.ensure_bg("1比1")
                self.assertEqual(rect2, rect)
                self.assertEqual(bg2, bg)
                self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
