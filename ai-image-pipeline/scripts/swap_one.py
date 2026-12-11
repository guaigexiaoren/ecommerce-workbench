#!/usr/bin/env python3
"""单张成品本地换脸：inswapper_128，不走 88API。

用于 `需二次调整/_AI_换人脸`。只替换人脸，保持衣服、姿势、背景像素尽量不变。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import cv2
from insightface.app import FaceAnalysis
from insightface.model_zoo import get_model

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app.config import load_config  # noqa: E402
from app.oneshot import front_face  # noqa: E402
from app.util import atomic_write, list_images  # noqa: E402
from face_identity_check import embed, faces_any, load_bgr, pick_face  # noqa: E402
from finalize_with_inswapper import (  # noqa: E402
    DEFAULT_MODEL, MIN_MODEL_BYTES, sharpen_face,
)


def project_faces(cfg, project: str) -> list[Path]:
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


def resolve_face(cfg, project: str, face: Path | None = None) -> Path | None:
    if face is not None:
        return Path(face)
    faces = project_faces(cfg, project)
    if not faces:
        return None
    return Path(front_face([str(p) for p in faces]))


def swap_image(
    app, swapper, image: Path, face: Path, out: Path, sharpen: str = "off",
) -> dict:
    """执行一次本地换脸并返回结果字典；不抛异常给调用方。"""
    if not image.is_file():
        return {"status": "failed", "error": f"输入图不存在: {image}"}
    if not face.is_file():
        return {"status": "failed", "error": f"人脸图不存在: {face}"}

    src_img = load_bgr(image)
    if src_img is None:
        return {"status": "failed", "error": f"输入图无法读取: {image}"}
    ref_img = load_bgr(face)
    if ref_img is None:
        return {"status": "failed", "error": f"人脸图无法读取: {face}"}

    src_face = pick_face(faces_any(app, src_img))
    if src_face is None:
        return {"status": "failed", "error": "成品里没有检测到人脸"}
    ref_face = pick_face(faces_any(app, ref_img))
    if ref_face is None:
        return {"status": "failed", "error": "参考人脸图里没有检测到人脸"}

    out_img = swapper.get(src_img, src_face, ref_face, paste_back=True)
    out_img = sharpen_face(out_img, src_face, sharpen)

    ok, buf = cv2.imencode(
        ".jpg", out_img, [int(cv2.IMWRITE_JPEG_QUALITY), 95],
    )
    if not ok:
        return {"status": "failed", "error": f"输出编码失败: {out}"}
    # cv2.imwrite 在 macOS 对中文路径不稳定，改用原子写字节。
    atomic_write(out, buf.tobytes())

    ref_emb, _ = embed(app, face)
    out_emb, _ = embed(app, out)
    sim_target = None
    if ref_emb is not None and out_emb is not None:
        sim_target = round(float(ref_emb @ out_emb), 4)

    status = "pass" if (sim_target is not None and sim_target >= 0.45) else "manual"
    return {
        "status": status, "output": str(out), "face": str(face),
        "source": str(image), "sim_target": sim_target,
    }


def _fail(error: str) -> int:
    print(json.dumps({"status": "failed", "error": error}, ensure_ascii=False))
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description="单张成品本地换脸")
    parser.add_argument("--config", required=True)
    parser.add_argument("--image", type=Path, required=True, help="待换脸成品")
    parser.add_argument("--out", type=Path, required=True, help="输出图")
    parser.add_argument("--face", type=Path, default=None, help="指定人脸图；默认取项目正面脸")
    parser.add_argument("--project", default="", help="项目名，用于定位固定资料库人脸")
    parser.add_argument("--sku", default="", help="货号，仅用于日志")
    parser.add_argument("--stem", default="", help="文件名，仅用于日志")
    parser.add_argument("--model", default=str(DEFAULT_MODEL))
    parser.add_argument("--sharpen", choices=("off", "light", "strong"), default="off")
    args = parser.parse_args()

    cfg = load_config(args.config)
    image = args.image
    if not image.is_file():
        return _fail(f"输入图不存在: {image}")

    face = resolve_face(cfg, args.project, args.face)
    if face is None:
        return _fail(f"找不到项目人脸: project={args.project or '-'}")
    if not face.is_file():
        return _fail(f"人脸图不存在: {face}")

    model_path = Path(args.model).expanduser()
    if not model_path.is_file() or model_path.stat().st_size < MIN_MODEL_BYTES:
        return _fail(
            f"inswapper 模型不可用: {model_path}；"
            "请确认 ~/.insightface/models/inswapper_128.onnx"
        )

    app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(1024, 1024))
    swapper = get_model(str(model_path), providers=["CPUExecutionProvider"])
    result = swap_image(app, swapper, image, face, args.out, args.sharpen)
    print(json.dumps(result, ensure_ascii=False))
    return 0 if result.get("status") == "pass" else 1


if __name__ == "__main__":
    raise SystemExit(main())
