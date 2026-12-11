import json
import tempfile
import unittest
from pathlib import Path

import scripts.apply_face_refresh as apply


class SummaryTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.run_dir = Path(self.td.name)

    def tearDown(self):
        self.td.cleanup()

    def write(self, data):
        (self.run_dir / "summary.json").write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )

    def test_finalize_results_are_normalized(self):
        self.write({"results": [{
            "id": 5, "final": "/tmp/final.jpg", "status": "pass",
        }]})
        entries = apply._load_summary(self.run_dir, None)
        self.assertEqual(entries[0]["task_id"], 5)
        self.assertEqual(entries[0]["output"], "/tmp/final.jpg")

    def test_refresh_entries_are_kept(self):
        self.write({"entries": [{
            "task_id": 7, "output": "/tmp/final.jpg", "status": "manual",
        }]})
        entries = apply._load_summary(self.run_dir, {7})
        self.assertEqual(entries[0]["task_id"], 7)
        self.assertEqual(entries[0]["status"], "manual")

    def test_ids_filter(self):
        self.write({"results": [
            {"id": 1, "final": "/tmp/1.jpg", "status": "pass"},
            {"id": 2, "final": "/tmp/2.jpg", "status": "pass"},
        ]})
        entries = apply._load_summary(self.run_dir, {2})
        self.assertEqual([e["task_id"] for e in entries], [2])


if __name__ == "__main__":
    unittest.main()
