from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import make_cfg, write_png

from app.api88 import ApiResult
from app.util import make_solid_png
import scripts.remove_watermark as remove_watermark


class RemoveWatermarkTest(unittest.TestCase):
    def test_source_without_task_writes_requested_jpg(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = make_cfg(base)
            src = base / "src.png"
            out = base / "out.jpg"
            write_png(src, 16, 16)
            argv = [
                "remove_watermark.py",
                "--config", "unused.json",
                "--task", "0",
                "--source", str(src),
                "--out", str(out),
                "--stage", "test_watermark",
                "--timeout", "60",
            ]
            with patch.object(remove_watermark, "load_config", return_value=cfg), \
                 patch.object(
                     remove_watermark.api88, "paid_chat",
                     return_value=ApiResult(
                         state="succeeded", image=make_solid_png(10, 10), ext="png",
                     ),
                 ), \
                 patch("sys.argv", argv):
                code = remove_watermark.main()
            self.assertEqual(code, 0)
            self.assertTrue(out.is_file())
            self.assertEqual(out.suffix, ".jpg")


if __name__ == "__main__":
    unittest.main()
