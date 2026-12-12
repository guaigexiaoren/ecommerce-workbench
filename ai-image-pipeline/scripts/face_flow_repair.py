#!/usr/bin/env python3
"""正式人脸修复流程：选人脸失败任务 -> 正面生成脸 A/B/C -> 写回并发布。

正常一次性流程不变；本命令专门修复 face_identity 失败的任务。

示例：
  python scripts/face_flow_repair.py \
    --config run/project_12.8/config.json \
    --source "/Volumes/AI作图/内部项目/AI 项目/12.8/浪清待生成款式图" \
    --workers 7
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db
from app.config import load_config


def _select_ids(cfg, limit: int = 0) -> list[int]:
    conn = db.connect(cfg)
    try:
        ids: list[int] = []
        for task in conn.execute(
            "SELECT id, prompt_json, qc_json FROM tasks WHERE qc_overall='fail' ORDER BY id"
        ):
            qc = json.loads(task["qc_json"] or "{}")
            bad = {
                key for key, value in (qc.get("items") or {}).items()
                if value.get("verdict") == "fail"
            }
            prompts = json.loads(task["prompt_json"] or "{}")
            if "face_identity" in bad and not prompts.get("skip_face"):
                ids.append(task["id"])
        return ids[:limit] if limit else ids
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="人脸失败修复流程")
    parser.add_argument("--config", required=True)
    parser.add_argument("--source", required=True, help="真实项目根目录")
    parser.add_argument("--ids", default="", help="逗号分隔任务 ID；为空则自动选人脸失败任务")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument(
        "--out-dir", default="run/project_12.8/face_flow_repair",
        help="批产目录；apply 脚本会扫描这个目录",
    )
    parser.add_argument("--no-publish", action="store_true")
    args = parser.parse_args()

    cfg = load_config(args.config)
    ids = [int(x) for x in args.ids.split(",") if x.strip()]
    if not ids:
        ids = _select_ids(cfg, args.limit)
    if not ids:
        print("没有人脸失败任务")
        return 0
    print(f"face-flow ids={len(ids)} workers={args.workers} out={args.out_dir}")

    batch_cmd = [
        sys.executable, "scripts/run_front_only_batch.py",
        "--config", args.config,
        "--ids", ",".join(map(str, ids)),
        "--workers", str(args.workers),
        "--out-dir", args.out_dir,
    ]
    print("run:", " ".join(batch_cmd))
    rc = subprocess.run(batch_cmd, check=False).returncode
    if rc != 0:
        print(f"批量流程返回 {rc}，仍尝试应用已完成的结果")

    apply_cmd = [
        sys.executable, "scripts/apply_face_flow_results.py",
        "--config", args.config,
        "--source", args.source,
        "--ids", ",".join(map(str, ids)),
    ]
    if args.no_publish:
        apply_cmd.append("--dry-run")
    print("apply:", " ".join(apply_cmd))
    subprocess.run(apply_cmd, check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
