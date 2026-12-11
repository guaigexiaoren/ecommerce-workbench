#!/usr/bin/env python3
"""对已生成的换脸成品补跑 QC（不重新出图）。

--ref-name 为空时，用任务原图作为姿势/衣服/背景基准；
做"换衣后只换脸"时传 --ref-name clothes_on_masked.png，用换衣成品作基准。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402
from app.config import load_config  # noqa: E402
from app.face_gen import qc_swapped_base  # noqa: E402
from app.oneshot import front_face, task_faces  # noqa: E402
from app.util import atomic_write  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--ids", required=True)
    parser.add_argument("--base-dir", required=True)
    parser.add_argument("--name", default="masked_swap.jpg")
    parser.add_argument("--ref-name", default="")
    parser.add_argument("--llm-model", default="")
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.llm_model:
        cfg = replace(cfg, llm_model=args.llm_model)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    pcfg = replace(
        cfg,
        db_path=out_dir / "pilot.db",
        artifacts_dir=out_dir / "artifacts",
        cache_dir=out_dir / "cache",
        logs_dir=out_dir / "logs",
        daily_paid_call_limit=cfg.daily_paid_call_limit or 200,
    )
    pcfg.ensure_dirs()
    db.init_db(pcfg)

    ids = [int(x) for x in args.ids.split(",") if x.strip()]
    prod = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    prod.row_factory = sqlite3.Row
    rows = {r["id"]: r for r in prod.execute(
        f"SELECT * FROM tasks WHERE id IN ({','.join('?' * len(ids))})", ids
    )}
    prod.close()

    base_dir = Path(args.base_dir)
    results = []
    for tid in ids:
        task = rows[tid]
        out = base_dir / f"task_{tid}" / args.name
        if not out.is_file():
            print(f"{tid}: missing {out}")
            continue
        face = Path(front_face(task_faces(task)))
        ref = task
        if args.ref_name:
            ref = dict(task)
            ref["model_path"] = str(base_dir / f"task_{tid}" / args.ref_name)
        conn = db.connect(pcfg)
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            qc, call = qc_swapped_base(conn, pcfg, ref, out, face, stage="qc_existing_swap")
        finally:
            conn.close()
        if not qc:
            print(f"{tid}: unknown {call.error}")
            results.append({"id": tid, "error": call.error})
            continue
        atomic_write(out.parent / "masked_swap_qc.json", json.dumps(
            qc, ensure_ascii=False, indent=2).encode())
        results.append({"id": tid, "qc": qc})
        print(f"{tid}: face_is_target={qc.get('face_is_target')} "
              f"face_not_masked={qc.get('face_not_masked')} "
              f"overall={qc.get('overall')} {qc.get('reason','')[:50]}")
    atomic_write(out_dir / "summary.json", json.dumps(
        results, ensure_ascii=False, indent=2).encode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
