#!/usr/bin/env python3
"""最小付费探针：1 次文本 + 1 次单图生成，判断 88API 当前是否可用。"""
from __future__ import annotations

import sys
import time
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import api88, db
from app.config import load_config
from app.prompts import build_chat_body


def main() -> int:
    cfg = load_config(sys.argv[1])
    out = Path(sys.argv[2])
    pcfg = replace(
        cfg,
        db_path=out / "probe.db",
        artifacts_dir=out / "artifacts",
        cache_dir=out / "cache",
        logs_dir=out / "logs",
        daily_paid_call_limit=10,
    )
    pcfg.ensure_dirs()
    db.init_db(pcfg)
    conn = db.connect(pcfg)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        text_body = build_chat_body(cfg, cfg.llm_model, "回复一个词：ok", [])
        r = api88.paid_chat(
            conn, pcfg, task_id=1, stage="probe_text", attempt=0,
            model=cfg.llm_model, body=text_body, expect="text",
        )
        print(f"text: {r.state} http={r.http_status} {(r.text or '')[:80]!r}", flush=True)

        img = Path(sys.argv[3])
        model = sys.argv[4] if len(sys.argv) > 4 else cfg.image_model
        body = build_chat_body(
            cfg, model, "把这张图整体稍微提亮一点，其他不变。", [str(img)],
            image_resolution=cfg.image_resolution,
        )
        r2 = api88.paid_chat(
            conn, pcfg, task_id=2, stage="probe_image", attempt=int(time.time()),
            model=model, body=body, expect="image",
        )
        print(
            f"image: {r2.state} http={r2.http_status} bytes={len(r2.image or b'')} "
            f"err={(r2.error or '')[:160]}", flush=True,
        )
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
