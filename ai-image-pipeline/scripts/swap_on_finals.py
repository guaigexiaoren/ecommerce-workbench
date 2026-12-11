#!/usr/bin/env python3
"""只换脸：在已生成的成品图上替换为项目正面真实脸，不重绘衣服。"""
from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db
from app.config import load_config
from app.oneshot import front_face, task_faces
from app.util import atomic_write, now_iso

sys.path.insert(0, str(Path(__file__).resolve().parent))
from run_face_swap_only import _pass, _qc, _swap  # noqa: E402

NAMES = ("variantB.png", "post_swap.png", "variantC.png", "variantA.png")


def _base(run_dir: Path, tid: int) -> Path | None:
    d = run_dir / "artifacts" / f"task_{tid}"
    for name in NAMES:
        p = d / name
        if p.is_file():
            return p
    return None


def _one(cfg, pcfg, tid: int, base: Path, face: Path, out: Path) -> dict:
    conn = db.connect(pcfg)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        out_path, call = _swap(conn, pcfg, tid, base, face, out, "swap_final")
        if not out_path and call.state == "failed_known":
            out_path, call = _swap(conn, pcfg, tid, base, face, out, "swap_final")
        if not out_path:
            return {"id": tid, "status": "failed", "error": f"{call.state} {call.error}"}
        qc, qcall = _qc(conn, pcfg, tid, base, out_path, face, "swap_final_qc")
        if not qc:
            return {"id": tid, "status": "unknown", "error": qcall.error}
        status = "pass" if _pass(qc) else "manual"
        return {"id": tid, "status": status, "qc": qc, "output": str(out_path),
                "base": str(base)}
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--run-dir", required=True)
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--ids", required=True)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--front", default="")
    args = parser.parse_args()

    cfg = load_config(args.config)
    run_dir = Path(args.run_dir)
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

    conn0 = db.connect(cfg)
    ids = [int(x) for x in args.ids.split(",") if x.strip()]
    rows = {r["id"]: dict(r) for r in conn0.execute(
        f"SELECT * FROM tasks WHERE id IN ({','.join('?' * len(ids))})", ids
    )}
    conn0.close()

    face = Path(args.front) if args.front else Path(
        front_face(task_faces(rows[ids[0]]))
    )
    print(f"front={face}", flush=True)

    jobs = []
    for tid in ids:
        base = _base(run_dir, tid)
        if not base:
            print(f"task {tid}: 没有成品，跳过", flush=True)
            continue
        jobs.append((tid, base, out_dir / f"task_{tid}_swap.jpg"))

    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {
            pool.submit(_one, cfg, pcfg, tid, base, face, out): tid
            for tid, base, out in jobs
        }
        for fut in as_completed(futs):
            tid = futs[fut]
            try:
                item = fut.result()
            except Exception as exc:  # noqa: BLE001
                item = {"id": tid, "status": "error", "error": str(exc)}
            results.append(item)
            print(f"task {tid}: {item['status']} {item.get('error', '')}", flush=True)

    results.sort(key=lambda x: x["id"])
    atomic_write(out_dir / "summary.json", json.dumps({
        "generated_at": now_iso(), "front": str(face), "results": results,
    }, ensure_ascii=False, indent=2).encode())
    print(f"done pass={sum(1 for x in results if x['status']=='pass')}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
