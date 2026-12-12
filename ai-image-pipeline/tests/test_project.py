import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from helpers import build_role_tree, make_cfg

from app import db
from app import project as project_module
from app.pipeline import Pipeline
from app.project import Project, load_project
from app.scanner import scan_once


class ProjectConfigTest(unittest.TestCase):
    def test_descriptor_and_run_dir_override(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            root.mkdir()
            config = base / "config.json"
            config.write_text(json.dumps({
                "root": str(root),
                "run_dir": str(base / "run"),
                "image_model": "m",
                "llm_model": "l",
            }), encoding="utf-8")
            descriptor = base / "proj.json"
            descriptor.write_text(json.dumps({
                "name": "proj",
                "mode": "generate",
                "config": str(config),
                "source": str(base / "source"),
                "run_dir": str(base / "run" / "proj"),
                "review": {"port": 8799},
            }), encoding="utf-8")

            project = load_project(descriptor)
            self.assertEqual(project.name, "proj")
            self.assertEqual(project.mode, "generate")
            self.assertEqual(project.source, base / "source")

            cfg = project.config()
            self.assertEqual(cfg.run_dir, base / "run" / "proj")
            self.assertEqual(cfg.db_path, base / "run" / "proj" / "state.db")
            self.assertEqual(cfg.review_port, 8799)


class FinalizeCommandTest(unittest.TestCase):
    def test_finalize_passes_gpen_options(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            project = Project(
                name="proj",
                mode="generate",
                config_path=base / "config.json",
                run_dir=base / "run",
                options={"finalize": {
                    "face_mode": "front",
                    "sharpen": "off",
                    "gpen": True,
                    "gpen_model": "/models/gpen.onnx",
                }},
            )
            args = SimpleNamespace(
                out_dir=None, ids="7", force=True, dry_run=False,
            )
            with patch.object(project_module, "_run", return_value=0) as run:
                code = project_module.finalize(project, args)
            self.assertEqual(code, 0)
            cmd = run.call_args.args[0]
            self.assertIn("--sharpen", cmd)
            self.assertIn("off", cmd)
            self.assertIn("--gpen", cmd)
            self.assertIn("--gpen-model", cmd)
            self.assertIn("/models/gpen.onnx", cmd)
            self.assertIn("--force", cmd)


class ScanScopeTest(unittest.TestCase):
    def test_project_and_sku_filters(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            root = base / "素材"
            build_role_tree(root, sku="货号1")
            shutil.copytree(root / "项目A", root / "项目B")
            cfg = make_cfg(base, root)
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                summary = scan_once(cfg, conn, projects=["项目B"], skus=["货号1"])
                rows = conn.execute("SELECT project, sku FROM tasks").fetchall()
                self.assertEqual(summary["created"], 2)
                self.assertEqual({(r["project"], r["sku"]) for r in rows},
                                 {("项目B", "货号1")})
            finally:
                conn.close()


class ClaimScopeTest(unittest.TestCase):
    def test_claim_respects_project_and_task_filters(self):
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            cfg = make_cfg(base)
            db.init_db(cfg)
            conn = db.connect(cfg)
            try:
                for idx, project in enumerate(("p1", "p2"), start=1):
                    db.insert_task(
                        conn, task_key=f"k{idx}", project=project, sku="s",
                        model_path="/x/m.png", model_hash="m",
                        face_path=None, face_hash=None,
                        clothing_paths=["/x/c.png"], clothing_hashes=["c"],
                        task_type="上装", clothing_roles=[],
                    )
                conn.commit()
                self.assertEqual(Pipeline(cfg, projects=["p2"]).claim(conn)["project"], "p2")
                conn.rollback()
                self.assertEqual(Pipeline(cfg, task_ids=[1]).claim(conn)["project"], "p1")
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
