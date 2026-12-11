from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import make_cfg

from app import db
from app.api88 import ApiResult
from app.watermark_audit import (
    audit_images, audit_project, parse_list, route_flagged, scan_candidates,
)


def touch(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")


class WatermarkAuditTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.source = self.base / "源"
        self.sku = self.source / "货号1"
        ai = self.sku / "AI成品"
        touch(ai / "成功对比图" / "1_AI.jpg")
        touch(ai / "成功对比图" / "2_AI.jpg")
        touch(ai / "成功对比图" / "4_对比.jpg")
        touch(ai / "人工审核" / "3_AI_人工调整.jpg")
        touch(ai / "确认图" / "1_AI_已处理_去水印.jpg")
        touch(ai / "需二次调整" / "2_AI_去水印.jpg")

    def tearDown(self):
        self.td.cleanup()

    def test_candidate_filters(self):
        self.assertEqual(scan_candidates(self.source), [])
        review = scan_candidates(self.source, include_review=True)
        self.assertEqual([p.name for p in review], ["3_AI_人工调整.jpg"])

    def test_route_flagged_preserves_actions(self):
        src = self.sku / "AI成品" / "人工审核" / "3_AI_人工调整.jpg"
        routed = route_flagged([src])
        self.assertEqual(
            routed[0],
            self.sku / "AI成品" / "需二次调整" / "3_AI_人工调整_去水印.jpg",
        )
        self.assertTrue(routed[0].is_file())

    def test_missing_index_is_treated_as_flagged(self):
        cfg = make_cfg(self.base, self.base / "素材")
        db.init_db(cfg)
        conn = db.connect(cfg)
        paths = [Path("/tmp/1_AI.jpg"), Path("/tmp/2_AI.jpg")]
        try:
            with patch("app.watermark_audit.build_chat_body", return_value={}), \
                 patch(
                     "app.watermark_audit.api88.paid_chat",
                     return_value=ApiResult(
                         state="succeeded",
                         text='[{"index":1,"has_watermark":false}]',
                     ),
                 ):
                results = audit_images(conn, cfg, paths)
            self.assertFalse(results[str(paths[0])])
            self.assertTrue(results[str(paths[1])])
        finally:
            conn.close()

    def test_parse_list_fenced(self):
        obj = parse_list('说明\n```json\n[{"index":1,"has_watermark":true}]\n```')
        self.assertEqual(obj, [{"index": 1, "has_watermark": True}])

    def test_audit_project_routes_only_flagged(self):
        cfg = make_cfg(self.base, self.base / "素材")
        db.init_db(cfg)
        conn = db.connect(cfg)
        try:
            with patch("app.watermark_audit.build_chat_body", return_value={}), \
                 patch(
                     "app.watermark_audit.api88.paid_chat",
                     return_value=ApiResult(
                         state="succeeded",
                         text='[{"index":1,"has_watermark":true},'
                              '{"index":2,"has_watermark":false}]',
                     ),
                 ):
                summary = audit_project(
                    conn, cfg, self.source, include_review=True,
                )
            self.assertEqual(summary["checked"], 1)
            self.assertEqual(summary["flagged"], 1)
            self.assertEqual(len(summary["routed"]), 1)
            self.assertTrue(Path(summary["routed"][0]).is_file())
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
