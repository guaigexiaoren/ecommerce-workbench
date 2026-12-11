#!/usr/bin/env python3
"""对比文本/视觉模型的延迟：同一组 2 张图 + JSON 输出。"""
from __future__ import annotations

import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import api88, db
from app.config import load_config
from app.prompts import build_chat_body

PROMPT = (
    "图1 和图2 是否是同一个人？只输出 JSON："
    '{"same_person": true, "score": 0}'
)


def main() -> int:
    cfg = load_config(sys.argv[1])
    out = Path(sys.argv[2])
    images = sys.argv[3:5]
    models = sys.argv[5:] or [cfg.llm_model]
    pcfg = replace(
        cfg,
        db_path=out / "probe.db",
        artifacts_dir=out / "artifacts",
        cache_dir=out / "cache",
        logs_dir=out / "logs",
        daily_paid_call_limit=50,
    )
    pcfg.ensure_dirs()
    db.init_db(pcfg)
    conn = db.connect(pcfg)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        for i, model in enumerate(models):
            body = build_chat_body(cfg, model, PROMPT, images)
            t0 = time.time()
            r = api88.paid_chat(
                conn, pcfg, task_id=100 + i, stage=f"bench_{i}", attempt=0,
                model=model, body=body, expect="text",
            )
            dt = time.time() - t0
            print(
                f"{model:28s} {r.state:12s} {dt:6.1f}s "
                f"http={r.http_status} out={(r.text or '')[:60]!r} err={(r.error or '')[:60]}",
                flush=True,
            )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
