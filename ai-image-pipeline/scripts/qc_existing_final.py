#!/usr/bin/env python3
"""对已有成品补跑 8 项 QC（不重新出图），用于同口径对比。"""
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
from app.face_gen import run_pilot_qc  # noqa: E402
from app.util import atomic_write  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--ids", required=True)
    parser.add_argument("--base-dir", required=True)
    parser.add_argument("--name", default="variantB.png")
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
        path = base_dir / f"task_{tid}" / args.name
        if not path.is_file():
            print(f"{tid}: missing {path}")
            continue
        conn = db.connect(pcfg)
        conn.execute("PRAGMA foreign_keys=OFF")
        try:
            qc, call = run_pilot_qc(conn, pcfg, rows[tid], path, "existing_final")
        finally:
            conn.close()
        if not qc:
            print(f"{tid}: unknown {call.error}")
            results.append({"id": tid, "error": call.error})
            continue
        items = {k: v.get("verdict") for k, v in (qc.get("items") or {}).items()}
        atomic_write(path.parent / "final_qc_existing.json", json.dumps(
            qc, ensure_ascii=False, indent=2).encode())
        results.append({"id": tid, "overall": qc.get("_overall"), "items": items})
        print(f"{tid}: {qc.get('_overall')} " +
              " ".join(f"{k}={v}" for k, v in items.items()))
    atomic_write(out_dir / "summary.json", json.dumps(
        results, ensure_ascii=False, indent=2).encode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
