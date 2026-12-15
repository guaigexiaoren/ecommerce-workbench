from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from helpers import make_cfg, write_png

from app import api88, db
from app.pipeline import Pipeline
from app.review import make_server
from app.second_edit import parse_actions, run_second_edit
from app.util import make_solid_png


class SecondEditTest(unittest.TestCase):
    def test_parse_actions_only_matches_whole_tokens(self):
        self.assertEqual(parse_actions("去水印_换人脸"), ["去水印", "换人脸"])
        self.assertEqual(parse_actions("换人脸 换发型"), ["换人脸"])
        self.assertEqual(parse_actions("不要换人脸"), [])
        self.assertEqual(parse_actions("领口再圆一点"), [])

    def test_run_second_edit_watermark_then_local_swap(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = make_cfg(base)
            cfg.config_path = base / "config.json"
            db.init_db(cfg)
            conn = db.connect(cfg)
            model = base / "model.png"
            final = base / "final.png"
            write_png(model)
            write_png(final)
            row = db.insert_task(
                conn, task_key="second-1", project="项目A", sku="货号1",
                model_path=str(model), model_hash="m",
                face_path=None, face_hash=None,
                clothing_paths=[str(model)], clothing_hashes=["c"],
            )
            conn.execute(
                "UPDATE tasks SET final_path=?, review_note=? WHERE id=?",
                (str(final), "去水印_换人脸", row["id"]),
            )
            conn.commit()
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
            seen = {}

            def fake_chat(*args, **kwargs):
                seen["model"] = kwargs["model"]
                seen["stage"] = kwargs["stage"]
                return api88.ApiResult(
                    state="succeeded", image=make_solid_png(20, 20), ext="png",
                )

            def fake_run(cmd, **kwargs):
                seen["swap_image"] = cmd[cmd.index("--image") + 1]
                out = Path(cmd[cmd.index("--out") + 1])
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(make_solid_png(20, 20))
                return SimpleNamespace(returncode=0, stdout='{"status": "pass"}', stderr="")

            with patch("app.second_edit.api88.paid_chat", side_effect=fake_chat), \
                 patch("app.second_edit.subprocess.run", side_effect=fake_run):
                ok, result, output = run_second_edit(conn, cfg, task)
            conn.close()
            self.assertTrue(ok, result.error)
            self.assertEqual(seen["model"], cfg.watermark_model)
            self.assertEqual(seen["stage"], "watermark_remove")
            self.assertTrue(seen["swap_image"].endswith("_wm.jpg"))
            self.assertTrue(output.name.endswith("_face.jpg"))
            self.assertTrue(output.is_file())

    def test_review_redo_with_actions_sets_second_stage(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = make_cfg(base, layout="project_date")
            db.init_db(cfg)
            conn = db.connect(cfg)
            model = cfg.root / "项目A" / "12月14日" / "货号1" / "模特图" / "1.png"
            final = cfg.artifacts_dir / "1" / "final.jpg"
            write_png(model)
            write_png(final)
            row = db.insert_task(
                conn, task_key="second-2", project="项目A", sku="货号1",
                model_path=str(model), model_hash="m",
                face_path=None, face_hash=None,
                clothing_paths=[str(model)], clothing_hashes=["c"],
            )
            conn.execute(
                "UPDATE tasks SET status='NEEDS_REVIEW', final_path=?, "
                "prompt_json='{\"one_shot_prompt\": \"base\"}' WHERE id=?",
                (str(final), row["id"]),
            )
            conn.commit()
            conn.close()
            server = make_server(cfg)
            port = server.server_address[1]
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/tasks/{row['id']}/decision",
                    data=json.dumps({
                        "action": "redo_with_note", "note": "去水印_换人脸",
                        "from_stage": "generate",
                    }).encode(),
                    headers={
                        "Content-Type": "application/json",
                        "X-Review-Token": cfg.review_token,
                    },
                    method="POST",
                )
                with urllib.request.urlopen(req) as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                server.shutdown()
                server.server_close()
            conn = db.connect(cfg)
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
            conn.close()
            self.assertEqual(task["status"], "REDO_QUEUED")
            self.assertEqual(task["resume_stage"], "second")
            self.assertEqual(task["review_note"], "去水印_换人脸")
            self.assertEqual(json.loads(task["prompt_json"])["one_shot_prompt"], "base")

    def test_second_stage_skips_auto_retry_on_qc_fail(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = make_cfg(base)
            db.init_db(cfg)
            conn = db.connect(cfg)
            model = base / "model.png"
            final = base / "final.png"
            edited = base / "edited.jpg"
            write_png(model)
            write_png(final)
            write_png(edited)
            row = db.insert_task(
                conn, task_key="second-3", project="项目A", sku="货号1",
                model_path=str(model), model_hash="m",
                face_path=None, face_hash=None,
                clothing_paths=[str(model)], clothing_hashes=["c"],
            )
            conn.execute(
                "UPDATE tasks SET status='REDO_QUEUED', resume_stage='second', "
                "review_note='去水印_换人脸', final_path=? WHERE id=?",
                (str(final), row["id"]),
            )
            conn.commit()
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
            pipeline = Pipeline(cfg)
            with patch(
                "app.pipeline.run_second_edit",
                return_value=(
                    True, api88.ApiResult(state="succeeded"), edited,
                ),
            ) as second, patch(
                "app.pipeline.run_qc",
                return_value=(True, {"overall": "fail"}),
            ), patch.object(Pipeline, "_save_generated"), patch.object(
                Pipeline, "_deliver"
            ):
                pipeline.process(conn, task)
            updated = conn.execute("SELECT * FROM tasks WHERE id=?", (row["id"],)).fetchone()
            conn.close()
            second.assert_called_once()
            self.assertEqual(updated["status"], "NEEDS_REVIEW")
            self.assertEqual(updated["final_path"], str(edited))
            self.assertEqual(updated["resume_stage"], "generate")
            self.assertEqual(updated["attempt"], 0)


if __name__ == "__main__":
    unittest.main()
