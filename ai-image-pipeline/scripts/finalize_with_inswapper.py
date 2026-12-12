#!/usr/bin/env python3
"""成品后处理：换衣成品 -> inswapper 只换脸 -> 8 项 QC。

输入是一个批次目录（run_front_only_batch.py 的 --out-dir），里面每个任务有
variantB.png / post_swap.png / variantA.png。输出到 --out-dir/task_<id>/final.jpg。
inswapper 本地免费；QC 走 paid_chat 台账（--no-qc 可跳过）。
用 ./scripts/py.sh 运行。
"""
from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np
from insightface.app import FaceAnalysis
from insightface.model_zoo import get_model
from insightface.utils.face_align import estimate_norm

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app import db  # noqa: E402
from app.config import load_config  # noqa: E402
from app.face_gen import (  # noqa: E402
    clean_pass, failed_items, pick_angle_face, run_pilot_qc,
)
from app.oneshot import front_face, task_faces  # noqa: E402
from app.util import atomic_write, now_iso  # noqa: E402
from face_identity_check import faces_any, load_bgr, pick_face  # noqa: E402
from probe_mask_swap import _metrics  # noqa: E402

SOURCE_NAMES = ("variantB.png", "post_swap.png", "variantA.png", "variantC.png")
DEFAULT_MODEL = Path.home() / ".insightface" / "models" / "inswapper_128.onnx"
MIN_MODEL_BYTES = 100_000_000
DEFAULT_GPEN_MODEL = Path.home() / ".insightface" / "models" / "gpen_bfr_256.onnx"
MIN_GPEN_BYTES = 50_000_000
GPEN_SIZE = 256
GPEN_BLEND = 0.5


def sharpen_face(img, face, strength: str):
    """可选的轻量脸部锐化；finalize 默认 light。"""
    if strength == "off" or face is None:
        return img
    amount, radius = (0.6, 1.2) if strength == "light" else (1.2, 1.8)
    h, w = img.shape[:2]
    x1, y1, x2, y2 = [int(v) for v in face.bbox]
    fw, fh = x2 - x1, y2 - y1
    x1 = max(0, x1 - int(fw * 0.25)); x2 = min(w, x2 + int(fw * 0.25))
    y1 = max(0, y1 - int(fh * 0.25)); y2 = min(h, y2 + int(fh * 0.25))
    crop = img[y1:y2, x1:x2].copy()
    blur = cv2.GaussianBlur(crop, (0, 0), radius)
    sharp = cv2.addWeighted(crop, 1 + amount, blur, -amount, 0)
    mask = np.zeros(crop.shape[:2], dtype=np.uint8)
    cv2.ellipse(mask, ((x2 - x1) // 2, (y2 - y1) // 2),
                (max(1, (x2 - x1) // 2 - 4), max(1, (y2 - y1) // 2 - 4)),
                0, 0, 360, 255, -1)
    soft = cv2.GaussianBlur(mask, (0, 0), 9.0).astype(np.float32) / 255.0
    alpha = soft[:, :, None]
    out = img.copy()
    out[y1:y2, x1:x2] = (crop.astype(np.float32) * (1 - alpha)
                         + sharp.astype(np.float32) * alpha).astype(np.uint8)
    return out


def _gpen_prepare(crop_bgr: np.ndarray) -> np.ndarray:
    """BGR uint8 -> RGB [-1,1] -> CHW [1,3,256,256]。"""
    rgb = crop_bgr[:, :, ::-1].astype(np.float32) / 255.0
    chw = rgb.transpose(2, 0, 1)
    return np.ascontiguousarray((chw - 0.5) / 0.5)[None]


def _gpen_normalize(output: np.ndarray) -> np.ndarray:
    """ONNX [1,3,256,256] -> BGR uint8。"""
    chw = np.asarray(output, dtype=np.float32)
    if chw.ndim == 4:
        chw = chw[0]
    chw = np.clip(chw, -1.0, 1.0)
    hwc = ((chw + 1.0) / 2.0).transpose(1, 2, 0)
    return np.rint(hwc * 255.0).astype(np.uint8)[:, :, ::-1]


def _gpen_mask(size: int = GPEN_SIZE) -> np.ndarray:
    """GPEN 贴回用的软边方形 mask（对齐 FaceFusion blur=0.3）。"""
    blur_amount = int(size * 0.5 * 0.3)
    edge = max(blur_amount // 2, 1)
    mask = np.ones((size, size), dtype=np.float32)
    mask[:edge, :] = 0
    mask[-edge:, :] = 0
    mask[:, :edge] = 0
    mask[:, -edge:] = 0
    return cv2.GaussianBlur(mask, (0, 0), blur_amount * 0.25)


def _check_gpen_session(session) -> None:
    expected = (1, 3, GPEN_SIZE, GPEN_SIZE)
    inputs = session.get_inputs()
    outputs = session.get_outputs()
    if len(inputs) != 1 or tuple(inputs[0].shape) != expected:
        actual = inputs[0].shape if inputs else None
        raise ValueError(f"GPEN 输入维度应为 {expected}，实际 {actual}")
    if len(outputs) != 1 or tuple(outputs[0].shape) != expected:
        actual = outputs[0].shape if outputs else None
        raise ValueError(f"GPEN 输出维度应为 {expected}，实际 {actual}")


def load_gpen_session(model_path: Path):
    import onnxruntime as ort

    session = ort.InferenceSession(
        str(model_path), providers=["CPUExecutionProvider"],
    )
    _check_gpen_session(session)
    return session


def gpen_face(img, face, session, blend: float = GPEN_BLEND):
    """换脸后 GPEN 增强；blend=0.5 即 50% 原图 + 50% 增强。"""
    if face is None or session is None or blend <= 0:
        return img
    kps = getattr(face, "kps", None)
    if kps is None:
        return img
    kps = np.asarray(kps, dtype=np.float32)
    if kps.shape != (5, 2):
        return img

    matrix = estimate_norm(kps, GPEN_SIZE, mode="arcface")
    crop = cv2.warpAffine(
        img, matrix, (GPEN_SIZE, GPEN_SIZE),
        flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE,
    )
    feed = {session.get_inputs()[0].name: _gpen_prepare(crop)}
    enhanced = _gpen_normalize(session.run(None, feed)[0])

    inverse = cv2.invertAffineTransform(matrix)
    h, w = img.shape[:2]
    paste = cv2.warpAffine(
        enhanced, inverse, (w, h),
        flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE,
    )
    mask = cv2.warpAffine(
        _gpen_mask(), inverse, (w, h),
        flags=cv2.INTER_LINEAR, borderMode=cv2.BORDER_CONSTANT, borderValue=0,
    )[:, :, None]
    pasted = (img.astype(np.float32) * (1.0 - mask)
              + paste.astype(np.float32) * mask)
    pasted = np.clip(pasted, 0, 255).astype(np.uint8)
    return cv2.addWeighted(img, 1.0 - blend, pasted, blend, 0)


def _find_source(task_dir: Path) -> Path | None:
    for name in SOURCE_NAMES:
        path = task_dir / name
        if path.is_file():
            return path
    return None


def _load_yaws(index_dir: Path) -> dict[int, float]:
    path = index_dir / "index.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {
        int(item["id"]): float(item["pose"][1])
        for item in data.get("masked", [])
        if item.get("pose")
    }


def _detect_yaw(app, model_path: Path) -> float:
    img = load_bgr(model_path)
    if img is None:
        return 0.0
    face = pick_face(faces_any(app, img))
    if face is None or getattr(face, "pose", None) is None:
        return 0.0
    return float(face.pose[1])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--run-dir", required=True, help="批次 out-dir（含 artifacts/）")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--ids", default="", help="逗号分隔；空=该批次 artifacts 下全部任务")
    parser.add_argument("--index-dir", default="", help="yaw 索引目录，默认 <run_dir>/masked_models")
    parser.add_argument("--model", default=str(DEFAULT_MODEL))
    # 实测：inswapper 用正面脸参考比同角度合成脸更稳（45°+ 任务 sim 高 0.15-0.24）。
    parser.add_argument("--face-mode", choices=("auto", "front"), default="front")
    parser.add_argument(
        "--yaw-from", choices=("model", "source"), default="model",
        help="auto 模式下用模特图 yaw（默认）还是实际待换脸图 yaw",
    )
    parser.add_argument("--no-qc", action="store_true")
    parser.add_argument("--sharpen", choices=("off", "light", "strong"), default="light")
    parser.add_argument("--gpen", action="store_true", help="换脸后做 GPEN 50%% 增强")
    parser.add_argument("--gpen-model", default=str(DEFAULT_GPEN_MODEL))
    parser.add_argument(
        "--qc-models", default="",
        help="逗号分隔 QC 备用模型；留空用项目配置的 llm_fallback_models",
    )
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()

    cfg = load_config(args.config)
    model_path = Path(args.model).expanduser()
    if not model_path.is_file() or model_path.stat().st_size < MIN_MODEL_BYTES:
        size = model_path.stat().st_size if model_path.is_file() else 0
        print(
            f"inswapper 模型不可用：{model_path}（{size} bytes）；"
            "请重新下载 ~/.insightface/models/inswapper_128.onnx",
            file=sys.stderr,
        )
        return 2

    gpen_session = None
    gpen_model = Path(args.gpen_model).expanduser()
    if args.gpen:
        size = gpen_model.stat().st_size if gpen_model.is_file() else 0
        if not gpen_model.is_file() or size < MIN_GPEN_BYTES:
            print(
                f"GPEN 模型不可用：{gpen_model}（{size} bytes）；"
                "请放到 ~/.insightface/models/gpen_bfr_256.onnx，"
                "或用 --gpen-model 指定",
                file=sys.stderr,
            )
            return 2
        try:
            gpen_session = load_gpen_session(gpen_model)
        except Exception as exc:  # noqa: BLE001
            print(f"GPEN 模型加载失败：{gpen_model}（{exc}）", file=sys.stderr)
            return 2

    run_dir = Path(args.run_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    fallback = [
        name.strip() for name in args.qc_models.split(",") if name.strip()
    ] if args.qc_models else list(cfg.llm_fallback_models)
    pcfg = replace(
        cfg,
        db_path=out_dir / "pilot.db",
        artifacts_dir=out_dir / "artifacts",
        cache_dir=out_dir / "cache",
        logs_dir=out_dir / "logs",
        daily_paid_call_limit=cfg.daily_paid_call_limit or 200,
        llm_fallback_models=fallback,
    )
    pcfg.ensure_dirs()
    db.init_db(pcfg)

    artifacts = run_dir / "artifacts"
    if args.ids:
        ids = [int(x) for x in args.ids.split(",") if x.strip()]
    else:
        ids = sorted(
            int(p.name.split("_", 1)[1])
            for p in artifacts.glob("task_*")
            if p.name.split("_", 1)[1].isdigit()
        )
    if not ids:
        print(f"{artifacts} 下没有 task_*", file=sys.stderr)
        return 2

    index_dir = Path(args.index_dir) if args.index_dir else cfg.run_dir / "masked_models"
    yaws = _load_yaws(index_dir)

    conn0 = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    conn0.row_factory = sqlite3.Row
    rows = {
        r["id"]: r for r in conn0.execute(
            f"SELECT * FROM tasks WHERE id IN ({','.join('?' * len(ids))})", ids
        )
    }
    conn0.close()

    app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(1024, 1024))
    swapper = get_model(str(model_path), providers=["CPUExecutionProvider"])

    results = []
    for tid in ids:
        task = rows.get(tid)
        if task is None:
            results.append({"id": tid, "status": "not_found"})
            print(f"{tid}: not_found")
            continue
        task_dir = artifacts / f"task_{tid}"
        src = _find_source(task_dir)
        if src is None:
            results.append({"id": tid, "status": "no_source"})
            print(f"{tid}: no_source")
            continue

        dst_dir = out_dir / f"task_{tid}"
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / "final.jpg"

        prompts = json.loads(task["prompt_json"] or "{}")
        if prompts.get("skip_face"):
            dst = dst_dir / f"final{src.suffix.lower()}"
            if args.force or not dst.is_file():
                shutil.copyfile(src, dst)
            results.append({
                "id": tid, "status": "skip_face", "source": str(src),
                "final": str(dst),
            })
            print(f"{tid}: skip_face -> {dst}")
            continue

        stale = (
            dst.is_file() and src.is_file()
            and dst.stat().st_mtime < src.stat().st_mtime
        )
        if dst.is_file() and not args.force and not stale:
            final_qc_path = dst_dir / "final_qc.json"
            qc = {}
            if final_qc_path.is_file():
                try:
                    qc = json.loads(final_qc_path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    qc = {}
            results.append({
                "id": tid,
                "status": "pass" if clean_pass(qc) else "skipped",
                "final": str(dst), "qc": qc,
            })
            print(f"{tid}: exists -> {dst}")
            continue

        src_img = load_bgr(src)
        src_face = pick_face(faces_any(app, src_img)) if src_img is not None else None
        if src_face is None:
            results.append({"id": tid, "status": "no_face_source", "source": str(src)})
            print(f"{tid}: no_face_source")
            continue

        faces = task_faces(task)
        if args.face_mode == "front":
            yaw = 0.0
        elif args.yaw_from == "source":
            yaw = float(src_face.pose[1]) if src_face.pose is not None else 0.0
        else:
            yaw = yaws.get(tid)
            if yaw is None:
                yaw = _detect_yaw(app, Path(task["model_path"]))
        ref = Path(front_face(faces)) if args.face_mode == "front" else Path(
            pick_angle_face(faces, yaw)
        )
        ref_img = load_bgr(ref)
        ref_face = pick_face(faces_any(app, ref_img)) if ref_img is not None else None
        if ref_face is None:
            results.append({"id": tid, "status": "no_face_ref", "reference": str(ref)})
            print(f"{tid}: no_face_ref {ref}")
            continue

        out_img = swapper.get(src_img, src_face, ref_face, paste_back=True)
        if gpen_session is not None:
            out_img = gpen_face(out_img, src_face, gpen_session)
        out_img = sharpen_face(out_img, src_face, args.sharpen)
        cv2.imwrite(str(dst), out_img, [int(cv2.IMWRITE_JPEG_QUALITY), 95])

        target = Path(front_face(faces))
        metrics = _metrics(app, dst, target, Path(task["model_path"]))
        item = {
            "id": tid, "status": "done", "source": str(src), "final": str(dst),
            "reference": str(ref), "yaw": round(yaw, 1), "metrics": metrics,
            "sharpen": args.sharpen,
            "gpen": 50 if gpen_session is not None else "off",
        }

        if not args.no_qc:
            qc, call = None, None
            conn = db.connect(pcfg)
            conn.execute("PRAGMA foreign_keys=OFF")
            try:
                qc, call = run_pilot_qc(
                    conn, pcfg, task, dst, "inswapper_final",
                )
            finally:
                conn.close()
            used_model = (call.model if call else "") or pcfg.llm_model
            item["qc_model"] = used_model
            if qc:
                qc = dict(qc)
                qc["_model"] = used_model
                atomic_write(dst_dir / "final_qc.json", json.dumps(
                    qc, ensure_ascii=False, indent=2).encode())
                item["qc"] = qc
                item["status"] = "pass" if clean_pass(qc) else "manual"
                item["failed"] = failed_items(qc)
                print(f"{tid}: {item['status']} failed={item['failed']} "
                      f"sim_target={metrics.get('sim_target')} model={used_model} -> {dst}")
            else:
                state = call.state if call else "unknown"
                item["status"] = "qc_unknown" if state == "unknown" else "manual"
                item["error"] = call.error if call else "no_qc"
                print(f"{tid}: {item['status']} {item['error']}")
        else:
            print(f"{tid}: done sim_target={metrics.get('sim_target')} -> {dst}")

        results.append(item)

    atomic_write(out_dir / "summary.json", json.dumps({
        "generated_at": now_iso(), "run_dir": str(run_dir),
        "sharpen": args.sharpen,
        "gpen": 50 if gpen_session is not None else "off",
        "gpen_model": str(gpen_model) if gpen_session is not None else "",
        "results": results,
    }, ensure_ascii=False, indent=2).encode())
    passed = sum(1 for x in results if x.get("status") in ("pass", "skip_face"))
    print(f"done {len(results)} pass={passed} -> {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
