import tempfile
import unittest
from pathlib import Path

from helpers import build_role_tree, build_set_tree, make_cfg, write_png

from app.roles import (
    BOTTOM, DETAIL_ROLES, SET, TOP, WHOLE_EFFECT_DIR,
    balance_details, check_counts, counts, scan_roles,
)


class RolesTest(unittest.TestCase):
    def test_top_roles(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "素材"
            build_role_tree(root)
            sku = root / "项目A" / TOP / "货号1"
            roles, unknown = scan_roles(sku, TOP)
            self.assertEqual(counts(roles), {"whole": 2, "detail": 5, "total": 7})
            self.assertEqual(unknown, [])
            self.assertTrue(all(r.part == TOP for r in roles))

    def test_set_roles_split_parts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "素材"
            build_set_tree(root)
            sku = root / "项目A" / SET / "货号1"
            roles, unknown = scan_roles(sku, SET)
            self.assertEqual(counts(roles)["whole"], 4)
            self.assertEqual(counts(roles)["detail"], 6)
            self.assertEqual({r.part for r in roles}, {TOP, BOTTOM})
            self.assertEqual(unknown, [])

    def test_legacy_whole_dir_still_scanned(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "素材"
            build_role_tree(root)
            sku = root / "项目A" / TOP / "货号1"
            clothing = sku / "衣服图"
            (clothing / "白底图").rename(clothing / "整体")
            roles, unknown = scan_roles(sku, TOP)
            self.assertEqual(counts(roles)["whole"], 2)
            self.assertEqual(unknown, [])

    def test_set_shared_worn_effect_is_read_once(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "素材"
            build_set_tree(root)
            sku = root / "项目A" / SET / "货号1"
            write_png(sku / "衣服图" / WHOLE_EFFECT_DIR / "01.png")
            roles, unknown = scan_roles(sku, SET)
            self.assertEqual(unknown, [])
            worn = [r for r in roles if r.group == WHOLE_EFFECT_DIR]
            self.assertEqual(len(worn), 1)
            self.assertEqual(worn[0].part, SET)

    def test_set_legacy_part_worn_effect_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "素材"
            build_set_tree(root)
            sku = root / "项目A" / SET / "货号1"
            write_png(sku / "衣服图" / TOP / WHOLE_EFFECT_DIR / "01.png")
            write_png(sku / "衣服图" / BOTTOM / WHOLE_EFFECT_DIR / "02.png")
            roles, _ = scan_roles(sku, SET)
            worn = [r for r in roles if r.group == WHOLE_EFFECT_DIR]
            self.assertEqual(len(worn), 1)
            self.assertTrue(worn[0].path.endswith("01.png"))

    def test_whole_effect_is_separate_group(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "素材"
            build_role_tree(root)
            sku = root / "项目A" / TOP / "货号1"
            write_png(sku / "衣服图" / WHOLE_EFFECT_DIR / "01.png")
            roles, unknown = scan_roles(sku, TOP)
            self.assertEqual(unknown, [])
            self.assertEqual(counts(roles), {"whole": 2, "detail": 5, "total": 8})
            worn = [r for r in roles if r.group == WHOLE_EFFECT_DIR]
            self.assertEqual(len(worn), 1)
            self.assertEqual(worn[0].role, WHOLE_EFFECT_DIR)

    def test_unknown_detail_role_is_reported(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "素材"
            build_role_tree(root)
            sku = root / "项目A" / TOP / "货号1"
            write_png(sku / "衣服图" / "细节" / "奇怪" / "01.png")
            _, unknown = scan_roles(sku, TOP)
            self.assertIn("奇怪", unknown)

    def test_new_detail_roles_and_alias(self):
        for role in ("门襟", "下摆", "肩部", "腰头", "裤脚", "裆部", "侧缝", "后袋", "走线"):
            self.assertIn(role, DETAIL_ROLES)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "素材"
            build_role_tree(root)
            sku = root / "项目A" / TOP / "货号1"
            write_png(sku / "衣服图" / "细节" / "腰头" / "01.png")
            write_png(sku / "衣服图" / "细节" / "裤头" / "02.png")
            roles, unknown = scan_roles(sku, TOP)
            self.assertNotIn("腰头", unknown)
            self.assertNotIn("裤头", unknown)
            self.assertEqual(sum(1 for r in roles if r.role == "腰头"), 2)

    def test_balance_details_alternates_parts(self):
        details = [
            {"part": TOP, "role": "领口", "path": "t1"},
            {"part": TOP, "role": "门襟", "path": "t2"},
            {"part": TOP, "role": "袖口", "path": "t3"},
            {"part": BOTTOM, "role": "腰头", "path": "b1"},
            {"part": BOTTOM, "role": "裤脚", "path": "b2"},
        ]
        picked = balance_details(details, 4, [TOP, BOTTOM])
        self.assertEqual([x["part"] for x in picked], [TOP, BOTTOM, TOP, BOTTOM])

    def test_count_gate(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_role_tree(root, details=3)
            cfg = make_cfg(base, root)
            roles, _ = scan_roles(root / "项目A" / TOP / "货号1", TOP)
            errors = check_counts(cfg, roles, model_count=2, face_count=4)
            self.assertIn("detail_too_few", errors)
            self.assertIn("clothing_too_few", errors)


if __name__ == "__main__":
    unittest.main()
