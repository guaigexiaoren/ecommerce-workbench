#!/usr/bin/env python3
"""验证角度模板：真实 describe + 正面脸 -> 生成脸 -> QC。"""
from __future__ import annotations

import json
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db
from app.config import load_config
from app.face_gen import ANGLE_PROMPT_FILE, angle_sentence, generate_synthetic_face, qc_synthetic_face


def main() -> int:
    cfg = load_config(sys.argv[1])
    desc = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8"))
    front = sys.argv[3]
    out_dir = Path(sys.argv[4])
    pcfg = replace(
        cfg,
        db_path=out_dir / "probe.db",
        artifacts_dir=out_dir / "artifacts",
        cache_dir=out_dir / "cache",
        logs_dir=out_dir / "logs",
        daily_paid_call_limit=10,
    )
    pcfg.ensure_dirs()
    db.init_db(pcfg)
    conn = db.connect(pcfg)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        print("angle:", angle_sentence(desc), flush=True)
        out = out_dir / "synthetic.png"
        synth, call = generate_synthetic_face(
            conn, pcfg, {"id": 1, "model_path": front}, desc, [front], out,
            prompt_file=ANGLE_PROMPT_FILE, stage="probe_synth",
        )
        print("generate:", call.state, call.http_status, synth, flush=True)
        if not synth:
            print("error:", call.error, flush=True)
            return 1
        qc, qcall = qc_synthetic_face(
            conn, pcfg, {"id": 1, "model_path": front}, synth, [front], desc,
            stage="probe_synth_qc", template=True,
        )
        print("qc:", qcall.state, qcall.http_status, flush=True)
        print(json.dumps(qc or {}, ensure_ascii=False)[:500], flush=True)
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
