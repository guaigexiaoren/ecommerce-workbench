import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import write_png

from app.util import best_aspect_ratio, image_size, prepare_image


class UtilImageTest(unittest.TestCase):
    def test_png_size_and_aspect(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.png"
            write_png(path, 120, 160)
            self.assertEqual(image_size(path), (120, 160))
            self.assertEqual(best_aspect_ratio(path), "3:4")

    def test_prepare_image_returns_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.png"
            write_png(path, 120, 160)
            data, mime = prepare_image(path, Path(td) / "cache")
            self.assertTrue(data)
            self.assertIn(mime, ("image/jpeg", "image/png"))

    def test_prepare_image_cache_hit_skips_source_decode_and_rekeys_on_mtime(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "a.png"
            write_png(path, 120, 160)
            cache = Path(td) / "cache"
            def fake_prepare(src, dst, max_edge):
                dst.write_bytes(b"jpeg-bytes")
                return True

            with patch("app.util._prepare_with_pillow", side_effect=fake_prepare) as pillow:
                first, mime = prepare_image(path, cache)
                self.assertEqual(mime, "image/jpeg")
                self.assertEqual(first, b"jpeg-bytes")
                self.assertEqual(pillow.call_count, 1)
                second, mime2 = prepare_image(path, cache)
                self.assertEqual(second, first)
                self.assertEqual(mime2, "image/jpeg")
                self.assertEqual(pillow.call_count, 1)
                self.assertEqual(len(list(cache.glob("*.jpg"))), 1)
                st = path.stat()
                os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
                prepare_image(path, cache)
                self.assertEqual(len(list(cache.glob("*.jpg"))), 2)


if __name__ == "__main__":
    unittest.main()
