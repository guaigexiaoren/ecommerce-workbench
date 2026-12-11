#!/usr/bin/env python3
"""批量本地换脸：一次加载 inswapper_128，处理多个单张成品。

输入 jobs JSON：
{"jobs": [{"id": "0", "image": "...", "out": "...", "project": "...", "face": ""}]}
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from insightface.app import FaceAnalysis
from insightface.model_zoo import get_model

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app.config import load_config  # noqa: E402
from swap_one import (  # noqa: E402
    DEFAULT_MODEL, MIN_MODEL_BYTES, resolve_face, swap_image,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="批量本地换脸")
    parser.add_argument("--config", required=True)
    parser.add_argument("--jobs", type=Path, required=True)
    parser.add_argument("--summary", type=Path, required=True)
    parser.add_argument("--model", default=str(DEFAULT_MODEL))
    parser.add_argument("--sharpen", choices=("off", "light", "strong"), default="off")
    args = parser.parse_args()

    cfg = load_config(args.config)
    payload = json.loads(args.jobs.read_text(encoding="utf-8"))
    jobs = payload.get("jobs") or []
    model_path = Path(args.model).expanduser()
    if not model_path.is_file() or model_path.stat().st_size < MIN_MODEL_BYTES:
        error = f"inswapper 模型不可用: {model_path}"
        results = [{"id": job.get("id"), "status": "failed", "error": error}
                   for job in jobs]
        args.summary.parent.mkdir(parents=True, exist_ok=True)
        args.summary.write_text(json.dumps({"results": results}, ensure_ascii=False,
                                           indent=2), encoding="utf-8")
        print(json.dumps({"results": results}, ensure_ascii=False))
        return 2

    app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(1024, 1024))
    swapper = get_model(str(model_path), providers=["CPUExecutionProvider"])

    results = []
    for job in jobs:
        jid = job.get("id")
        image = Path(str(job.get("image") or ""))
        out = Path(str(job.get("out") or ""))
        face = job.get("face")
        face_path = resolve_face(
            cfg, str(job.get("project") or ""),
            Path(face) if face else None,
        )
        if face_path is None:
            result = {"status": "failed", "error": "找不到项目人脸"}
        else:
            try:
                result = swap_image(app, swapper, image, face_path, out, args.sharpen)
            except Exception as exc:  # noqa: BLE001 - 单张失败不拖垮整批
                result = {"status": "failed", "error": str(exc)}
        result["id"] = jid
        results.append(result)
        print(f"{jid}: {result.get('status')} {result.get('error', '')}", flush=True)

    args.summary.parent.mkdir(parents=True, exist_ok=True)
    args.summary.write_text(
        json.dumps({"results": results}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(json.dumps({"results": results}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
