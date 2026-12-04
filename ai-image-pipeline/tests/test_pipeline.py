import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from helpers import make_cfg

from app import api88, db
from app.models import (
    NEEDS_REVIEW, PENDING, PROMPT_RUNNING, REDO_QUEUED, UNKNOWN_BILLING, transition,
)
from app.pipeline import Pipeline, recover_inflight
from app.util import now_iso


def insert_task(conn, key="k1", project="项目A", sku="货号1"):
    return db.insert_task(
        conn,
        task_key=key, project=project, sku=sku,
        model_path="/x/model.png", model_hash="m",
        face_path=None, face_hash=None,
        clothing_paths=["/x/clothing.png"], clothing_hashes=["c"],
        task_type="上装", clothing_roles=[],
    )


def add_sent_call(conn, task_id: int, sent_at: str | None = None):
    conn.execute(
        "INSERT INTO api_calls(task_id, stage, attempt, model, endpoint, state, sent_at, created_at) "
        "VALUES(?,?,?,?,?,'sent',?,?)",
        (task_id, "generate", 0, "m", "http://x", sent_at or now_iso(), now_iso()),
    )
    conn.commit()


def add_unknown_call(conn, task_id: int, created_at: str | None = None):
    ts = created_at or now_iso()
    conn.execute(
        "INSERT INTO api_calls(task_id, stage, attempt, model, endpoint, state, "
        "sent_at, finished_at, created_at) VALUES(?,?,?,?,?,'unknown',?,?,?)",
        (task_id, "generate", 0, "m", "http://x", ts, ts, ts),
    )
    conn.commit()


class PipelineRecoveryTest(unittest.TestCase):
    def test_recover_inflight_commits(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                task = insert_task(conn)
                transition(conn, task["id"], PENDING, PROMPT_RUNNING, task["version"])
                conn.commit()
                add_sent_call(conn, task["id"], sent_at="2000-01-01T00:00:00+00:00")
                recover_inflight(conn, cfg)
                conn.close()

                again = db.connect(cfg)
                try:
                    row = again.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                    call = again.execute(
                        "SELECT * FROM api_calls WHERE task_id=?", (task["id"],)
                    ).fetchone()
                    self.assertEqual(row["status"], UNKNOWN_BILLING)
                    self.assertEqual(call["state"], "unknown")
                finally:
                    again.close()
            finally:
                pass

    def test_recover_does_not_steal_recent_sent_call(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                task = insert_task(conn)
                transition(conn, task["id"], PENDING, PROMPT_RUNNING, task["version"])
                conn.commit()
                add_sent_call(conn, task["id"])  # 刚发出的请求，可能是另一个进程在跑
                recover_inflight(conn, cfg)
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                call = conn.execute("SELECT * FROM api_calls WHERE task_id=?", (task["id"],)).fetchone()
                self.assertEqual(row["status"], PROMPT_RUNNING)
                self.assertEqual(call["state"], "sent")
            finally:
                conn.close()

    def test_recover_unknown_running_task(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                task = insert_task(conn)
                transition(conn, task["id"], PENDING, PROMPT_RUNNING, task["version"])
                conn.commit()
                add_unknown_call(conn, task["id"])
                recover_inflight(conn, cfg)
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                self.assertEqual(row["status"], UNKNOWN_BILLING)
            finally:
                conn.close()

    def test_claim_blocks_recent_unknown_call(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                task = insert_task(conn)
                transition(conn, task["id"], PENDING, PROMPT_RUNNING, task["version"])
                conn.commit()
                add_unknown_call(conn, task["id"])
                claimed = Pipeline(cfg).claim(conn)
                self.assertIsNone(claimed)
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                self.assertEqual(row["status"], UNKNOWN_BILLING)
            finally:
                conn.close()

    def test_claim_blocks_unfinished_sent_call(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                task = insert_task(conn)
                transition(conn, task["id"], PENDING, PROMPT_RUNNING, task["version"])
                conn.commit()
                add_sent_call(conn, task["id"])

                claimed = Pipeline(cfg).claim(conn)
                self.assertIsNone(claimed)
                row = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                self.assertEqual(row["status"], UNKNOWN_BILLING)
            finally:
                conn.close()

    def test_claim_respects_task_filter(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                first = insert_task(conn, key="k1", sku="货号1")
                second = insert_task(conn, key="k2", sku="货号2")
                conn.commit()
                claimed = Pipeline(cfg, task_ids=[second["id"]]).claim(conn)
                self.assertIsNotNone(claimed)
                self.assertEqual(claimed["id"], second["id"])
                self.assertNotEqual(claimed["id"], first["id"])
            finally:
                conn.close()

    def test_framing_mismatch_blocks_before_generation(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                task = insert_task(conn)
                transition(conn, task["id"], PENDING, PROMPT_RUNNING, task["version"])
                conn.commit()
                task = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                face = {
                    "visible": False, "swappable": False, "path": "/x/face.png",
                    "view": "", "confidence": "high",
                    "model_framing": "lower_body",
                    "model_framing_note": "只有下装和腿部",
                    "model_framing_confidence": "high",
                    "reason": "只有下装", "warning": "", "result": None,
                }
                pipeline = Pipeline(cfg)
                with patch("app.pipeline.select_generation_face", return_value=face), \
                        patch("app.pipeline.generate_prompts") as gen, \
                        patch("app.pipeline.run_generate") as run:
                    pipeline.process(conn, task)

                gen.assert_not_called()
                run.assert_not_called()
                final = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                self.assertEqual(final["status"], NEEDS_REVIEW)
                prompts = json.loads(final["prompt_json"])
                self.assertTrue(prompts["framing_mismatch"])
                self.assertEqual(prompts["model_framing"], "lower_body")
                alerts = conn.execute(
                    "SELECT * FROM alerts WHERE kind='framing_mismatch'"
                ).fetchall()
                self.assertEqual(len(alerts), 1)
            finally:
                conn.close()

    def test_redo_without_reference_plan_restarts_prompt(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                task = insert_task(conn)
                transition(conn, task["id"], PENDING, NEEDS_REVIEW, task["version"],
                           prompt_json='{"one_shot_prompt":"x"}')
                conn.commit()
                task = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                transition(conn, task["id"], NEEDS_REVIEW, REDO_QUEUED, task["version"],
                           resume_stage="generate")
                conn.commit()
                task = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                face = {
                    "visible": True, "swappable": True, "path": "/x/face.png",
                    "view": "正面", "confidence": "high",
                    "model_framing": "full_body", "model_framing_note": "",
                    "model_framing_confidence": "high",
                    "reason": "", "warning": "", "result": None,
                }
                pipeline = Pipeline(cfg)
                with patch("app.pipeline.select_generation_face", return_value=face), \
                        patch("app.pipeline.generate_prompts",
                              return_value=({"one_shot_prompt": "new", "reference_plan": [{"kind": "model"}]}, None)) as gen, \
                        patch("app.pipeline.run_generate",
                              return_value=(False, api88.ApiResult(state="failed_known", error="stop"), None)):
                    pipeline.process(conn, task)
                gen.assert_called_once()
            finally:
                conn.close()

    def test_low_confidence_framing_is_treated_unknown(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                task = insert_task(conn)
                transition(conn, task["id"], PENDING, PROMPT_RUNNING, task["version"])
                conn.commit()
                task = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                face = {
                    "visible": False, "swappable": False, "path": "/x/face.png",
                    "view": "", "confidence": "high",
                    "model_framing": "lower_body", "model_framing_note": "只有下装",
                    "model_framing_confidence": "low",
                    "reason": "", "warning": "", "result": None,
                }
                pipeline = Pipeline(cfg)
                with patch("app.pipeline.select_generation_face", return_value=face), \
                        patch("app.pipeline.generate_prompts",
                              return_value=({"one_shot_prompt": "x", "reference_plan": [{"kind": "model"}]}, None)) as gen, \
                        patch("app.pipeline.run_generate",
                              return_value=(False, api88.ApiResult(state="failed_known", error="stop"), None)):
                    pipeline.process(conn, task)
                self.assertEqual(gen.call_args.kwargs["model_framing"], "")
            finally:
                conn.close()

    def test_redo_from_qc_enters_qc(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = make_cfg(Path(td))
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                task = insert_task(conn)
                transition(conn, task["id"], PENDING, NEEDS_REVIEW, task["version"],
                           final_path="/x/final.png",
                           prompt_json='{"one_shot_prompt":"x","reference_plan":[{"kind":"model"}]}')
                conn.commit()
                task = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                transition(conn, task["id"], NEEDS_REVIEW, REDO_QUEUED, task["version"],
                           resume_stage="qc")
                conn.commit()
                task = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()

                pipeline = Pipeline(cfg)
                with patch("app.pipeline.run_qc", return_value=(True, {"overall": "pass", "items": {}})) as run_qc, \
                        patch.object(pipeline, "_deliver"):
                    pipeline.process(conn, task)
                run_qc.assert_called_once()
                final = conn.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
                self.assertEqual(final["status"], NEEDS_REVIEW)
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
