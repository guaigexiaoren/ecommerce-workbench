#!/usr/bin/env python3
"""只换脸：复用现有衣服成品，本地 inswapper + ArcFace 初筛 + 低分付费 QC。

三个项目：
- 12.8 / 周粥：从 state.db 取旧成品（final_path），排除已走新流程、skip_face。
- 君君：扫描 <source>/<sku>/待换脸图/，无 state.db。

不产生任何生图调用；付费只发生在低分/姿势异常时的 1 次脸 QC。
用 .venv-face/bin/python 运行。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import zlib
from dataclasses import replace
from pathlib import Path

import cv2
import numpy as np
from insightface.app import FaceAnalysis
from insightface.model_zoo import get_model

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from app import db  # noqa: E402
from app.config import load_config  # noqa: E402
from app.face_gen import pick_angle_face, qc_swapped_base  # noqa: E402
from app.oneshot import front_face  # noqa: E402
from app.util import atomic_write, now_iso  # noqa: E402
from face_identity_check import faces_any, load_bgr, pick_face  # noqa: E402

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp"}
DEFAULT_MODEL = Path.home() / ".insightface" / "models" / "inswapper_128.onnx"
MIN_MODEL_BYTES = 100_000_000
QC_FALLBACKS = ("gemini-3.8-flash", "gemini-3-flash", "gemini-3.1-pro-preview")


def _json(value, default):
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _dedupe(paths):
    seen, out = set(), []
    for path in paths:
        text = str(path)
        key = str(Path(text).resolve()) if Path(text).exists() else text
        if key in seen:
            continue
        seen.add(key)
        out.append(text)
    return out


def _task_faces(task, extra_dir: Path | None = None) -> list[str]:
    paths = [str(p) for p in _json(task["face_paths"], []) if p]
    if not paths and task["face_path"]:
        paths = [str(task["face_path"])]
    if extra_dir and extra_dir.is_dir():
        paths.extend(
            str(p) for p in sorted(extra_dir.iterdir())
            if p.is_file() and p.suffix.lower() in IMAGE_EXTS
        )
    return _dedupe(paths)


def _out_path(out_dir: Path, task_id: int, source: Path) -> Path:
    ext = source.suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png"):
        ext = ".jpg"
    return out_dir / f"task_{task_id}" / f"final{ext}"


def build_db_entries(cfg, project: str, source_root: Path | None,
                     out_dir: Path, ids: set[int] | None = None) -> list[dict]:
    """从 state.db 建清单；project=12.8 时排除已走新流程/已刷新任务。"""
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    entries: list[dict] = []
    try:
        rows = conn.execute("SELECT * FROM tasks ORDER BY id").fetchall()
    finally:
        conn.close()

    extra = (source_root / "人脸图") if project == "zhouzhou" and source_root else None
    for task in rows:
        tid = int(task["id"])
        if ids is not None and tid not in ids:
            continue
        prompts = _json(task["prompt_json"], {})
        if prompts.get("skip_face"):
            continue
        final = str(task["final_path"] or "")
        normalized = final.replace("\\", "/")
        if project == "12.8" and (
            "inswapper_all/" in normalized or "batch23_inswapper/" in normalized
        ):
            continue
        if "/face_refresh/" in normalized or normalized.startswith("run/face_refresh/"):
            continue
        source = Path(final) if final else None
        if source is None or not source.is_file():
            fallback = cfg.run_dir / "face_flow" / "artifacts" / f"task_{tid}" / "variantB.png"
            if fallback.is_file():
                source = fallback
        if source is None or not source.is_file():
            entries.append({
                "key": f"id:{tid}", "task_id": tid, "id": tid,
                "sku": task["sku"], "source": final, "faces": [],
                "out": "", "status": "error", "error": "no_source",
            })
            continue
        faces = _task_faces(task, extra)
        entries.append({
            "key": f"id:{tid}", "task_id": tid, "id": tid,
            "sku": task["sku"], "source": str(source), "faces": faces,
            "out": str(_out_path(out_dir, tid, source)),
            "model_path": task["model_path"],
            "references": {
                "model_path": task["model_path"],
                "prompt_json": task["prompt_json"],
            },
        })
    return entries


def build_dir_entries(source_root: Path, out_dir: Path) -> list[dict]:
    """君君：扫描 待换脸图；无 DB。"""
    faces_dir = source_root / "人脸图"
    faces = [
        str(p) for p in sorted(faces_dir.iterdir())
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS
    ] if faces_dir.is_dir() else []
    entries: list[dict] = []
    for sku_dir in sorted(source_root.iterdir()):
        if not sku_dir.is_dir() or sku_dir.name in ("人脸图", "详情页模板"):
            continue
        src_dir = sku_dir / "待换脸图"
        if not src_dir.is_dir():
            continue
        for src in sorted(src_dir.iterdir()):
            if not src.is_file() or src.suffix.lower() not in IMAGE_EXTS:
                continue
            tid = zlib.crc32(f"{sku_dir.name}/{src.name}".encode()) & 0xFFFFFFFF
            name = src.name
            if src.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                name = f"{src.stem}.jpg"
            entries.append({
                "key": f"dir:{sku_dir.name}/{src.name}",
                "task_id": tid, "id": None,
                "sku": sku_dir.name, "source": str(src), "faces": faces,
                "out": str(out_dir / sku_dir.name / name),
                "publish_name": name,
                "model_path": str(src),
            })
    return entries


def select_reference(faces: list[str], yaw: float, mode: str = "front") -> str:
    """inswapper 参考脸：实测正面优于同角度合成脸，默认正面。"""
    if not faces:
        return ""
    if mode == "front":
        return front_face(faces)
    return pick_angle_face(faces, yaw)


def needs_qc(sim_target, pose_delta, min_sim: float, max_pose: float) -> bool:
    if sim_target is None or pose_delta is None:
        return True
    return float(sim_target) < min_sim or abs(float(pose_delta)) > max_pose


def qc_ok(qc: dict | None) -> bool:
    if not qc:
        return False
    pose = qc.get("pose_preserved")
    pose_ok = pose is True or str(pose).lower() in ("true", "pass", "yes")
    quality = qc.get("image_quality")
    quality_ok = quality is None or str(quality).lower() in ("pass", "true", "yes")
    return (
        qc.get("face_is_target") == "pass"
        and pose_ok
        and quality_ok
    )


def _cos(a, b) -> float:
    return float(np.dot(a.normed_embedding, b.normed_embedding))


def _write_image(path: Path, image) -> bool:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix.lower() in (".jpg", ".jpeg"):
        return bool(cv2.imwrite(str(path), image, [int(cv2.IMWRITE_JPEG_QUALITY), 95]))
    return bool(cv2.imwrite(str(path), image))


def process_entry(entry: dict, app, swapper, pcfg, conn_qc, args) -> dict:
    """换脸 + 指标；低分/姿势异常时跑 1 次脸 QC。"""
    result = dict(entry)
    result.pop("references", None)
    source = Path(entry["source"])
    out = Path(entry["out"]) if entry.get("out") else None
    if out is None:
        return result
    if out.is_file() and not args.force and entry.get("status") in (
        "pass", "manual", "qc_unknown"
    ):
        return result

    image = load_bgr(source)
    if image is None:
        result.update(status="error", error="unreadable_source")
        return result
    src_face = pick_face(faces_any(app, image))
    if src_face is None:
        result.update(status="no_face", error="no_source_face")
        return result

    faces = entry.get("faces") or []
    yaw = float(src_face.pose[1]) if src_face.pose is not None else 0.0
    ref_path = select_reference(faces, yaw, args.face_mode)
    ref_image = load_bgr(Path(ref_path)) if ref_path else None
    ref_face = pick_face(faces_any(app, ref_image)) if ref_image is not None else None
    if ref_face is None and faces:
        ref_path = front_face(faces)
        ref_image = load_bgr(Path(ref_path)) if ref_path else None
        ref_face = pick_face(faces_any(app, ref_image)) if ref_image is not None else None
    if ref_face is None:
        result.update(status="no_ref", error="no_reference_face", yaw=round(yaw, 1))
        return result

    out_image = swapper.get(image, src_face, ref_face, paste_back=True)
    if not _write_image(out, out_image):
        result.update(status="error", error="write_failed")
        return result

    new_face = pick_face(faces_any(app, out_image))
    front_path = front_face(faces) if faces else ""
    front_image = load_bgr(Path(front_path)) if front_path else None
    front = pick_face(faces_any(app, front_image)) if front_image is not None else None
    metrics = {
        "sim_target": round(_cos(new_face, front), 4) if new_face and front else None,
        "sim_original": round(_cos(src_face, front), 4) if front else None,
        "pose": round(float(new_face.pose[1]), 1) if new_face and new_face.pose is not None else None,
        "srcyaw": round(yaw, 1),
        "pose_delta": round(float(new_face.pose[1]) - yaw, 1)
        if new_face and new_face.pose is not None else None,
        "det": round(float(new_face.det_score), 3) if new_face else None,
    }
    result.update(
        status="pass", output=str(out), reference=str(ref_path),
        yaw=round(yaw, 1), metrics=metrics, finished_at=now_iso(),
    )

    if args.no_qc:
        if needs_qc(metrics["sim_target"], metrics["pose_delta"],
                    args.qc_min_sim, args.qc_max_pose):
            result["status"] = "manual"
            result["qc"] = {"skipped": True, "reason": "low_score_no_qc"}
        return result

    if not needs_qc(metrics["sim_target"], metrics["pose_delta"],
                    args.qc_min_sim, args.qc_max_pose):
        result["qc"] = {"source": "arcface", "reason": "metric_pass"}
        return result

    pseudo = dict(entry.get("references") or {})
    pseudo["id"] = entry["task_id"]
    pseudo["model_path"] = str(source)
    models = [pcfg.llm_model]
    extra = args.qc_models.split(",") if args.qc_models else QC_FALLBACKS
    for name in extra:
        name = name.strip()
        if name and name not in models:
            models.append(name)
    qc, call, used_model = None, None, pcfg.llm_model
    for model in models:
        used_model = model
        qc, call = qc_swapped_base(
            conn_qc, replace(pcfg, llm_model=model), pseudo, out, ref_path,
            stage="face_refresh_qc",
        )
        if call.state == "succeeded" and qc is not None:
            break
        print(f"{entry['key']}: QC {model} {call.state}，切换下一个模型", flush=True)
    result["qc_model"] = used_model
    if call is not None and call.state == "unknown" and qc is None:
        result.update(status="qc_unknown", error=call.error)
        return result
    if call is None or call.state != "succeeded" or qc is None:
        result.update(status="manual", error=(call.error if call else "no_qc") or "qc_parse_failed")
        result["qc"] = qc or {}
        return result
    qc = dict(qc)
    qc["_model"] = used_model
    result["qc"] = qc
    atomic_write(
        out.parent / "face_qc.json",
        json.dumps(qc, ensure_ascii=False, indent=2).encode(),
    )
    if qc_ok(qc):
        result["status"] = "pass"
    else:
        result["status"] = "manual"
        result["failed"] = "face_qc"
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True,
                        choices=("12.8", "12.9", "zhouzhou", "junjun"))
    parser.add_argument("--config", required=True)
    parser.add_argument("--source", default="", help="NAS 项目根目录（周粥/君君必填）")
    parser.add_argument("--out-dir", default="")
    parser.add_argument("--ids", default="", help="逗号分隔任务 ID（DB 项目）")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-qc", action="store_true")
    parser.add_argument(
        "--qc-models", default="",
        help="逗号分隔 QC 模型；默认主模型 + gemini-3.8-flash + gemini-3-pro",
    )
    parser.add_argument("--qc-min-sim", type=float, default=0.55)
    parser.add_argument("--qc-max-pose", type=float, default=10.0)
    parser.add_argument(
        "--face-mode", choices=("front", "auto"), default="front",
        help="front=正面脸参考（默认，实测更稳）；auto=按源图 yaw 选角度脸",
    )
    parser.add_argument("--model", default=str(DEFAULT_MODEL))
    args = parser.parse_args()

    cfg = load_config(args.config)
    source_root = Path(args.source).expanduser() if args.source else None
    out_dir = Path(args.out_dir) if args.out_dir else cfg.run_dir.parent / "face_refresh" / args.project
    out_dir.mkdir(parents=True, exist_ok=True)

    ids = {int(x) for x in args.ids.split(",") if x.strip()} if args.ids.strip() else None
    if args.project == "junjun":
        if source_root is None or not source_root.is_dir():
            print("君君需要 --source 指向 君君待生成款式图", file=sys.stderr)
            return 2
        entries = build_dir_entries(source_root, out_dir)
    else:
        entries = build_db_entries(cfg, args.project, source_root, out_dir, ids)

    if args.limit:
        entries = entries[: args.limit]
    counts = {}
    for entry in entries:
        counts[entry.get("status", "ready")] = counts.get(entry.get("status", "ready"), 0) + 1
    print(json.dumps({"project": args.project, "out_dir": str(out_dir),
                      "entries": len(entries), "counts": counts}, ensure_ascii=False))
    if args.dry_run:
        for entry in entries[:10]:
            print(entry["key"], entry.get("sku"), entry.get("source"), "->", entry.get("out"))
        return 0

    model_path = Path(args.model).expanduser()
    if not model_path.is_file() or model_path.stat().st_size < MIN_MODEL_BYTES:
        print(f"inswapper 模型不可用：{model_path}", file=sys.stderr)
        return 2

    app = FaceAnalysis(name="buffalo_l", providers=["CPUExecutionProvider"])
    app.prepare(ctx_id=-1, det_size=(1024, 1024))
    swapper = get_model(str(model_path), providers=["CPUExecutionProvider"])

    pcfg = replace(
        cfg,
        db_path=out_dir / "pilot.db",
        artifacts_dir=out_dir / "artifacts",
        cache_dir=out_dir / "cache",
        logs_dir=out_dir / "logs",
    )
    pcfg.ensure_dirs()
    db.init_db(pcfg)
    conn_qc = db.connect(pcfg)
    # 伪 task_id 只用于台账，不写 tasks 表；关掉外键以复用 paid_chat。
    conn_qc.execute("PRAGMA foreign_keys=OFF")

    summary_path = out_dir / "summary.json"
    previous = {}
    if summary_path.is_file():
        try:
            old = json.loads(summary_path.read_text(encoding="utf-8"))
            previous = {x["key"]: x for x in old.get("entries", []) if x.get("key")}
        except (OSError, ValueError):
            previous = {}

    results = []
    try:
        for index, entry in enumerate(entries, start=1):
            old = previous.get(entry["key"])
            if old and old.get("status") in ("pass", "manual", "qc_unknown") \
                    and not args.force and Path(old.get("output", "")).is_file():
                results.append(old)
                continue
            result = process_entry(entry, app, swapper, pcfg, conn_qc, args)
            results.append(result)
            counts = {}
            for item in results:
                counts[item.get("status", "?")] = counts.get(item.get("status", "?"), 0) + 1
            atomic_write(summary_path, json.dumps({
                "generated_at": now_iso(),
                "project": args.project,
                "config": str(args.config),
                "source": str(source_root) if source_root else "",
                "counts": counts,
                "entries": results,
            }, ensure_ascii=False, indent=2).encode())
            print(
                f"[{index}/{len(entries)}] {entry['key']} {result.get('status')} "
                f"sim={result.get('metrics', {}).get('sim_target')} "
                f"pose={result.get('metrics', {}).get('pose_delta')} -> {result.get('output')}",
                flush=True,
            )
    finally:
        conn_qc.close()

    counts = {}
    for item in results:
        counts[item.get("status", "?")] = counts.get(item.get("status", "?"), 0) + 1
    print(json.dumps({"done": len(results), "counts": counts}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
