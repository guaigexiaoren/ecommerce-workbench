#!/usr/bin/env python3
"""单张成品换脸（confirm_workflow 的“换人脸”步骤）。

只调用 88API 换脸 + 质检，不生成衣服、不改任务表。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from app import db
from app.config import load_config
from app.oneshot import front_face
from app.util import list_images
from run_face_swap_only import _pass, _qc, _swap


def _project_faces(cfg, project: str) -> list[Path]:
    name = cfg.face_name or project
    candidates = []
    if cfg.fixed_library:
        for candidate_name in dict.fromkeys((name, name.removesuffix("项目"))):
            candidates.append(
                Path(cfg.fixed_library) / "人脸库" / f"{candidate_name}人脸图"
            )
    if project:
        candidates.append(Path(cfg.root) / project / "人脸图")
    candidates.append(Path(cfg.root) / "人脸图")
    for directory in candidates:
        if directory.is_dir():
            faces = list_images(directory)
            if faces:
                return faces
    return []


def main() -> int:
    parser = argparse.ArgumentParser(description="单张成品换脸")
    parser.add_argument("--config", required=True)
    parser.add_argument("--image", type=Path, required=True, help="待换脸成品")
    parser.add_argument("--out", type=Path, required=True, help="输出图")
    parser.add_argument("--face", type=Path, default=None, help="指定人脸图；默认取项目正面脸")
    parser.add_argument("--project", default="", help="项目名，用于定位固定资料库人脸")
    parser.add_argument("--sku", default="", help="货号，仅用于日志")
    parser.add_argument("--stem", default="", help="文件名，仅用于日志")
    parser.add_argument("--stage", default="swap_one")
    parser.add_argument("--timeout", type=int, default=0)
    args = parser.parse_args()

    cfg = load_config(args.config)
    if args.timeout > 0:
        from dataclasses import replace

        cfg = replace(cfg, request_timeout_seconds=max(30, args.timeout))

    image = args.image
    if not image.is_file():
        print(json.dumps({"status": "failed", "error": f"输入图不存在: {image}"}, ensure_ascii=False))
        return 2

    face = args.face
    if face is None:
        faces = _project_faces(cfg, args.project)
        if not faces:
            print(json.dumps({
                "status": "failed",
                "error": f"找不到项目人脸: project={args.project or '-'}",
            }, ensure_ascii=False))
            return 2
        face = Path(front_face([str(p) for p in faces]))
    if not face.is_file():
        print(json.dumps({"status": "failed", "error": f"人脸图不存在: {face}"}, ensure_ascii=False))
        return 2

    conn = db.connect(cfg)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        out, call = _swap(
            conn, cfg, None, image, face, args.out, args.stage,
        )
        if not out:
            status = "unknown" if call.state == "unknown" else "failed"
            print(json.dumps({
                "status": status, "state": call.state, "error": call.error,
                "face": str(face), "image": str(image),
            }, ensure_ascii=False))
            return 1

        qc, qcall = _qc(
            conn, cfg, None, image, out, face, f"{args.stage}_qc",
        )
        if not qc:
            status = "unknown" if qcall.state == "unknown" else "failed"
            print(json.dumps({
                "status": status, "state": qcall.state, "error": qcall.error,
                "output": str(out),
            }, ensure_ascii=False))
            return 1

        status = "pass" if _pass(qc) else "manual"
        print(json.dumps({
            "status": status, "output": str(out), "qc": qc,
            "state": qcall.state, "face": str(face),
        }, ensure_ascii=False))
        return 0 if status == "pass" else 1
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
