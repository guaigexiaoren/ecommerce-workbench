from __future__ import annotations

import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import make_cfg

from app import db
from app.api88 import paid_chat


def text_ok():
    return 200, b'{"choices":[{"message":{"content":"ok"}}]}'


class ApiFallbackTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.base = Path(self.td.name)
        self.cfg = make_cfg(self.base)
        db.init_db(self.cfg)
        self.conn = db.connect(self.cfg)
        self.cfg.llm_fallback_models = ["fallback-llm"]
        self.cfg.image_fallback_models = []
        self.cfg.retry_failed_known = 0
        self.cfg.retry_unknown = False

    def tearDown(self):
        self.conn.close()
        self.td.cleanup()

    def call(self, model: str = "primary"):
        return paid_chat(
            self.conn, self.cfg,
            task_id=None, stage="test", attempt=0,
            model=model, body={"model": model, "messages": []}, expect="text",
        )

    def rows(self):
        return [
            (r["state"], r["model"])
            for r in self.conn.execute("SELECT state, model FROM api_calls ORDER BY id")
        ]

    def test_failed_known_switches_model(self):
        with patch(
            "app.api88._post_json",
            side_effect=[ConnectionRefusedError(), text_ok()],
        ):
            result = self.call()
        self.assertEqual(result.state, "succeeded")
        self.assertEqual(result.model, "fallback-llm")
        self.assertEqual(self.rows(), [
            ("failed_known", "primary"),
            ("succeeded", "fallback-llm"),
        ])

    def test_unknown_stops_without_switch(self):
        with patch("app.api88._post_json", return_value=(500, b"err")):
            result = self.call()
        self.assertEqual(result.state, "unknown")
        self.assertEqual(result.model, "primary")
        self.assertEqual(self.rows(), [("unknown", "primary")])

    def test_timeout_is_not_retried_by_default(self):
        self.cfg.retry_unknown = True
        self.cfg.retry_timeout = False
        with patch(
            "app.api88._post_json",
            side_effect=socket.timeout("timed out"),
        ) as post:
            result = self.call()
        self.assertEqual(post.call_count, 1)
        self.assertEqual(result.state, "unknown")
        self.assertTrue(result.timed_out)
        self.assertEqual(self.rows(), [("unknown", "primary")])

    def test_timeout_retry_opt_in(self):
        self.cfg.retry_timeout = True
        with patch(
            "app.api88._post_json",
            side_effect=[socket.timeout("timed out"), text_ok()],
        ):
            result = self.call()
        self.assertEqual(result.state, "succeeded")
        self.assertEqual(result.model, "fallback-llm")
        self.assertEqual(self.rows(), [
            ("unknown", "primary"),
            ("succeeded", "fallback-llm"),
        ])

    def test_retry_unknown_can_switch(self):
        self.cfg.retry_unknown = True
        with patch(
            "app.api88._post_json",
            side_effect=[(500, b"err"), text_ok()],
        ):
            result = self.call()
        self.assertEqual(result.state, "succeeded")
        self.assertEqual(result.model, "fallback-llm")
        self.assertEqual(self.rows(), [
            ("unknown", "primary"),
            ("succeeded", "fallback-llm"),
        ])

    def test_retry_unknown_retries_then_switches(self):
        self.cfg.retry_unknown = True
        self.cfg.retry_failed_known = 1
        with patch(
            "app.api88._post_json",
            side_effect=[(500, b"err"), (500, b"err"), text_ok()],
        ):
            result = self.call()
        self.assertEqual(result.state, "succeeded")
        self.assertEqual(result.model, "fallback-llm")
        self.assertEqual(self.rows(), [
            ("unknown", "primary"),
            ("unknown", "primary"),
            ("succeeded", "fallback-llm"),
        ])

    def test_retry_same_model_before_switch(self):
        self.cfg.retry_failed_known = 1
        with patch(
            "app.api88._post_json",
            side_effect=[
                ConnectionRefusedError(),
                ConnectionRefusedError(),
                text_ok(),
            ],
        ):
            result = self.call()
        self.assertEqual(result.state, "succeeded")
        self.assertEqual(result.model, "fallback-llm")
        self.assertEqual(self.rows(), [
            ("failed_known", "primary"),
            ("failed_known", "primary"),
            ("succeeded", "fallback-llm"),
        ])


if __name__ == "__main__":
    unittest.main()
