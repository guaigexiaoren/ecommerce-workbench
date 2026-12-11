#!/usr/bin/env python3
"""对一组已有成品算身份相似度/清晰度，用于方案1 前后对比。

用法：
  compare_face_metrics.py --config run/project_12.8/config.json \
    --ids 15,16,18 --base-dir run/project_12.8/refresh_real_front_DA244q43273p/artifacts \
    --names swapped_short.png,variantB.png --out run/project_12.8/baseline_metrics.json
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app.config import load_config  # noqa: E402
from app.oneshot import front_face, task_faces  # noqa: E402
from face_identity_check import cosine, embed  # noqa: E402
from probe_mask_swap import _metrics  # noqa: E402
from insightface.app import FaceAnalysis  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--ids", required=True)
    parser.add_argument("--base-dir", required=True)
    parser.add_argument("--names", default="swapped_short.png,variantB.png")
    parser.add_argument("--out", required=True)
    args = parser.parse_args()

    cfg = load_config(args.config)
    ids = [int(x) for x in args.ids.split(",") if x.strip()]
    names = [x for x in args.names.split(",") if x.strip()]
    base = Path(args.base_dir)

    app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(1024, 1024))

    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows = {r["id"]: r for r in conn.execute(
        f"SELECT * FROM tasks WHERE id IN ({','.join('?' * len(ids))})", ids
    )}
    conn.close()

    results = []
    for tid in ids:
        task = rows[tid]
        target = Path(front_face(task_faces(task)))
        original = Path(task["model_path"])
        for name in names:
            path = base / f"task_{tid}" / name
            if not path.is_file():
                continue
            m = _metrics(app, path, target, original)
            results.append({"id": tid, "name": name, "path": str(path), **m})
            print(f"{tid:>4} {name:<16} sim_target={m.get('sim_target')} "
                  f"sim_orig={m.get('sim_original')} sharp={m.get('sharpness')} "
                  f"pose={m.get('pose')}")
    Path(args.out).write_text(json.dumps(results, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    print(f"-> {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
