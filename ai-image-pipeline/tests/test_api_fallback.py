from __future__ import annotations

import json
import socket
import tempfile
import time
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

    def call(self, model: str = "primary", expect: str = "text"):
        return paid_chat(
            self.conn, self.cfg,
            task_id=None, stage="test", attempt=0,
            model=model, body={"model": model, "messages": []}, expect=expect,
        )

    def rows(self):
        return [
            (r["state"], r["model"])
            for r in self.conn.execute("SELECT state, model FROM api_calls ORDER BY id")
        ]

    def health(self) -> dict:
        return json.loads((self.cfg.run_dir / "model_health.json").read_text(encoding="utf-8"))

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

    def test_timeout_uses_stage_specific_limit(self):
        with patch("app.api88._post_json", return_value=(500, b"err")) as post:
            self.call(expect="text")
        self.assertEqual(post.call_args.args[3], 180)

        with patch("app.api88._post_json", return_value=(500, b"err")) as post:
            self.call(expect="image")
        self.assertEqual(post.call_args.args[3], 600)

    def test_three_text_timeouts_trip_model_and_switch(self):
        self.cfg.model_timeout_threshold = 3
        self.cfg.retry_timeout = False
        with patch(
            "app.api88._post_json",
            side_effect=[
                socket.timeout("timed out"),
                socket.timeout("timed out"),
                socket.timeout("timed out"),
                text_ok(),
            ],
        ) as post:
            first = self.call()
            second = self.call()
            third = self.call()

        self.assertEqual(first.state, "unknown")
        self.assertEqual(second.state, "unknown")
        self.assertEqual(third.state, "succeeded")
        self.assertEqual(third.model, "fallback-llm")
        self.assertEqual(post.call_count, 4)

        health = self.health()
        self.assertEqual(health["text"]["primary"]["strikes"], 3)
        self.assertGreater(health["text"]["primary"]["disabled_until"], time.time())

        with patch("app.api88._post_json", return_value=text_ok()) as post:
            after = self.call()
        self.assertEqual(after.model, "fallback-llm")
        self.assertEqual(post.call_count, 1)

    def test_all_models_tripped_returns_failed_known_without_call(self):
        self.cfg.model_timeout_threshold = 1
        self.cfg.retry_timeout = False
        with patch(
            "app.api88._post_json",
            side_effect=[socket.timeout("timed out"), socket.timeout("timed out")],
        ):
            first = self.call()
        self.assertEqual(first.state, "unknown")

        with patch("app.api88._post_json") as post:
            second = self.call()
        self.assertEqual(second.state, "failed_known")
        self.assertIn("冷却", second.error)
        self.assertEqual(post.call_count, 0)

    def test_success_resets_timeout_health(self):
        self.cfg.model_timeout_threshold = 3
        self.cfg.retry_timeout = False
        with patch(
            "app.api88._post_json",
            side_effect=[socket.timeout("timed out"), text_ok()],
        ):
            self.assertEqual(self.call().state, "unknown")
            self.assertEqual(self.call().state, "succeeded")
        self.assertEqual(self.health()["text"]["primary"]["strikes"], 0)
        self.assertEqual(self.health()["text"]["primary"]["disabled_until"], 0)

    def test_model_available_after_cooldown(self):
        (self.cfg.run_dir / "model_health.json").write_text(json.dumps({
            "text": {"primary": {
                "strikes": 3,
                "disabled_until": time.time() - 1,
            }},
        }), encoding="utf-8")
        with patch("app.api88._post_json", return_value=text_ok()) as post:
            result = self.call()
        self.assertEqual(result.state, "succeeded")
        self.assertEqual(result.model, "primary")
        self.assertEqual(post.call_count, 1)
        self.assertEqual(self.health()["text"]["primary"]["strikes"], 0)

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
