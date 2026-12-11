#!/usr/bin/env python3
"""君君项目：只替换 待换脸图/ 里的人脸，不做衣服生成。

- 只用项目正面人脸。
- 强换脸 + QC；失败后用正面生成同角度脸再换一次。
- pass 写 <sku>/已换脸/，manual 写 <sku>/已换脸_人工审核/；
  不写 待换脸图/，不建 tasks 行；付费调用写独立 pilot DB。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import api88, db
from app.config import load_config
from app.face_gen import (
    describe_face, generate_synthetic_face, qc_synthetic_face, synth_face_ok,
)
from app.prompts import build_chat_body, read_prompt_file
from app.util import (
    atomic_write, best_aspect_ratio, image_size, list_images, now_iso,
    save_jpeg_atomic, sha256_file,
)

STRONG_SWAP = (
    "【请务必生成一张符合以下描述的图像】，将【图1】中人物改为【图2】的人物。"
    "必须把图1的脸替换成图2的人脸，不能保留原模特的五官、脸型、肤色。"
    "保持图1的发型、衣服、姿势、背景、光线、构图、画幅不变。"
)


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _save(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(obj or {}, ensure_ascii=False, indent=2).encode())


def _unknown(conn, tid: int, stage: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM api_calls u "
        "WHERE u.task_id=? AND u.stage=? AND u.state='unknown' "
        "AND NOT EXISTS ("
        "  SELECT 1 FROM api_calls s WHERE s.task_id=u.task_id "
        "  AND s.stage=u.stage AND s.state='succeeded'"
        ") LIMIT 1",
        (tid, stage),
    ).fetchone() is not None


def _find_front(faces: list[Path], override: str = "") -> Path | None:
    if override:
        p = Path(override)
        return p if p.is_file() else None
    for p in faces:
        low = p.stem.lower()
        if not any(tok in low for tok in ("left", "right", "左", "右", "侧")):
            return p
    if len(faces) == 1:
        return faces[0]
    return None


def _swap(
    conn, cfg, tid: int, src: Path, face: Path, out: Path, stage: str,
) -> tuple[Path | None, api88.ApiResult]:
    prompt = (
        read_prompt_file(cfg, "pilot/face_swap_face_first.md")
        + "\n\n加强要求：必须把图2 的脸完整替换成图1 的人脸，不得保留原模特五官、"
        "脸型、肤色；保持图2 的发型、衣服、姿势、背景、光线、构图、画幅不变。"
    )
    body = build_chat_body(
        cfg, cfg.image_model, prompt, [str(face), str(src)],
        image_resolution=cfg.image_resolution,
        aspect_ratio=best_aspect_ratio(src),
    )
    result = api88.paid_chat(
        conn, cfg, task_id=tid, stage=stage, attempt=0,
        model=cfg.image_model, body=body, expect="image",
    )
    if result.state != "succeeded" or not result.image:
        return None, result
    save_jpeg_atomic(out, result.image)
    return out, result


def _qc(
    conn, cfg, tid: int, src: Path, swapped: Path, face: Path, stage: str,
) -> tuple[dict, api88.ApiResult]:
    text = read_prompt_file(cfg, "pilot/face_swap_only_qc.md")
    body = build_chat_body(
        cfg, cfg.llm_model, text, [str(src), str(swapped), str(face)],
    )
    result = api88.paid_chat(
        conn, cfg, task_id=tid, stage=stage, attempt=0,
        model=cfg.llm_model, body=body, expect="text",
    )
    if result.state != "succeeded":
        return {}, result
    qc = api88.extract_json(result.text or "") or {}
    req = best_aspect_ratio(src)
    size = image_size(swapped)
    src_size = image_size(src)
    aspect_ok = True
    if req and ":" in req and size and src_size:
        rw, rh = map(float, req.split(":", 1))
        want = rw / rh if rh else 0
        got = size[0] / size[1] if size[1] else 0
        aspect_ok = bool(want and abs(got - want) / want <= 0.03)
    changed = sha256_file(src) != sha256_file(swapped)
    qc["aspect_ok"] = aspect_ok
    qc["changed"] = changed
    qc["requested_aspect"] = req
    qc["actual_size"] = list(size or ())
    if not aspect_ok or not changed:
        qc["overall"] = "fail"
        qc["retry_advice"] = (
            "画幅变化超过3%" if not aspect_ok else "输出与原图完全相同，脸没有换"
        )
    return qc, result


def _pass(qc: dict) -> bool:
    return (
        qc.get("face_is_target") == "pass"
        and qc.get("overall") == "pass"
        and qc.get("image_quality") == "pass"
        and all(bool(qc.get(k)) for k in (
            "pose_preserved", "clothes_preserved", "background_lighting_preserved",
        ))
        and bool(qc.get("aspect_ok")) and bool(qc.get("changed"))
    )


def process_image(
    cfg, pcfg, task_id: int, src: Path, front: Path, sku_dir: Path,
    out_root: Path, out_name: str, force: bool, retry_manual: bool,
    retry_failed: bool = False,
) -> dict:
    result = {
        "sku": sku_dir.name, "source": str(src), "name": src.name,
        "status": "error", "error": "", "task_id": task_id,
    }
    conn = db.connect(pcfg)
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        qc_dir = out_root / "qc" / sku_dir.name
        art_dir = out_root / "artifacts" / sku_dir.name / src.stem
        qc_path = qc_dir / (src.stem + ".json")
        prior = _load(qc_path)
        if prior and not force:
            prev = prior.get("status")
            retry = (
                prev == "manual" and retry_manual
            ) or (
                prev in ("failed", "error") and retry_failed
            )
            # 已有 unknown 且没有成功记录时跳过；pass 也不重跑
            if prev in ("pass", "unknown") or not retry:
                result.update(status="skip_existing", prior=prev)
                return result

        primary = art_dir / "primary.jpg"
        synth_path = art_dir / "synthetic_face.png"
        retry_path = art_dir / "retry.jpg"
        desc_path = art_dir / "describe.json"
        best_path = primary
        best_qc: dict = {}
        unknown = ""

        # 第一次强换脸
        if _unknown(conn, task_id, "swap_only_primary"):
            result.update(status="unknown", error="primary prior unknown")
            return result
        out, call = _swap(conn, pcfg, task_id, src, front, primary, "swap_only_primary")
        if not out and call.state == "failed_known":
            out, call = _swap(conn, pcfg, task_id, src, front, primary, "swap_only_primary")
        if out:
            qc, qcall = _qc(conn, pcfg, task_id, src, out, front, "swap_only_qc")
            if qcall.state == "unknown":
                unknown = "primary qc unknown"
            best_qc = qc
            best_path = out
            if _pass(qc):
                result.update(status="pass", qc=qc)
                return _finish(result, qc, out, out_root, out_name, sku_dir, qc_path)
        elif call.state == "unknown":
            unknown = "primary unknown"

        # 第二次：描述原脸 -> 正面生成同角度脸 -> 再换
        desc = _load(desc_path)
        if not desc:
            if not _unknown(conn, task_id, "swap_only_describe"):
                desc, dcall = describe_face(conn, pcfg, {"id": task_id, "model_path": str(src)}, stage="swap_only_describe")
                if desc:
                    _save(desc_path, desc)
                elif dcall.state == "unknown":
                    unknown = "describe unknown"
        if desc:
            if not _unknown(conn, task_id, "swap_only_synth"):
                synth, scall = generate_synthetic_face(
                    conn, pcfg, {"id": task_id, "model_path": str(src)}, desc,
                    [str(front)], synth_path,
                    prompt_file="pilot/face_generate_angle.md",
                    stage="swap_only_synth",
                )
                if synth:
                    sqc, _ = qc_synthetic_face(
                        conn, pcfg, {"id": task_id, "model_path": str(src)},
                        synth, [str(front)], desc, stage="swap_only_synth_qc",
                        template=True,
                    )
                    if synth_face_ok(sqc) and not _unknown(conn, task_id, "swap_only_swap_retry"):
                        rpath, rcall = _swap(
                            conn, pcfg, task_id, src, synth, retry_path, "swap_only_swap_retry",
                        )
                        if not rpath and rcall.state == "failed_known":
                            rpath, rcall = _swap(
                                conn, pcfg, task_id, src, synth, retry_path, "swap_only_swap_retry",
                            )
                        if rpath:
                            rqc, _ = _qc(
                                conn, pcfg, task_id, src, rpath, synth, "swap_only_qc_retry",
                            )
                            if rqc:
                                best_qc, best_path = rqc, rpath
                            if _pass(rqc):
                                result.update(status="pass", qc=rqc)
                                return _finish(result, rqc, rpath, out_root, out_name, sku_dir, qc_path)
                        elif rcall.state == "unknown":
                            unknown = "retry unknown"
                elif scall.state == "unknown":
                    unknown = "synth unknown"

        if best_path and best_path.is_file():
            result.update(
                status="unknown" if unknown else "manual",
                error=unknown or "换脸后仍未通过质检",
                qc=best_qc,
            )
            return _finish(result, best_qc, best_path, out_root, out_name, sku_dir, qc_path)
        result.update(status="unknown" if unknown else "failed", error=unknown or "没有产出图片")
        _save(qc_path, result)
        return result
    except Exception as exc:  # noqa: BLE001
        result.update(status="error", error=str(exc))
        return result
    finally:
        conn.close()


def _finish(result: dict, qc: dict, image: Path, out_root: Path, out_name: str,
            sku_dir: Path, qc_path: Path) -> dict:
    review = result.get("status") != "pass"
    out_dir = sku_dir / (out_name + ("_人工审核" if review else ""))
    out_dir.mkdir(parents=True, exist_ok=True)
    suffix = ".jpeg" if result["name"].lower().endswith(".jpeg") else ".jpg"
    out = out_dir / (Path(result["name"]).stem + suffix)
    save_jpeg_atomic(out, image.read_bytes())
    result["output"] = str(out)
    result["renamed"] = out.name != result["name"]
    result["qc"] = qc
    _save(qc_path, result)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="只换脸：待换脸图 -> 已换脸")
    parser.add_argument("--config", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--run-dir", default="run/project_junjun/face_swap_only")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--skus", default="all")
    parser.add_argument("--front-face", default="")
    parser.add_argument("--out-name", default="已换脸")
    parser.add_argument("--limit-per-sku", type=int, default=0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--retry-manual", action="store_true")
    parser.add_argument("--retry-failed", action="store_true")
    parser.add_argument("--only", default="", help="逗号分隔文件名/文件名 stem")
    args = parser.parse_args()

    cfg = load_config(args.config)
    source = Path(args.source).expanduser().resolve()
    if not source.is_dir():
        raise SystemExit(f"源目录不存在: {source}")
    faces = list_images(source / "人脸图")
    front = _find_front(faces, args.front_face)
    if not front:
        raise SystemExit(f"找不到正面人脸: {source / '人脸图'}")
    front = front.resolve()

    sku_dirs = sorted(
        [p for p in source.iterdir() if p.is_dir() and (p / "待换脸图").is_dir()],
        key=lambda p: p.name,
    )
    if args.skus.strip().lower() != "all":
        wanted = {x.strip() for x in args.skus.split(",") if x.strip()}
        sku_dirs = [p for p in sku_dirs if p.name in wanted]

    out_root = Path(args.run_dir)
    pcfg = replace(
        cfg,
        db_path=out_root / "pilot.db",
        artifacts_dir=out_root / "artifacts",
        cache_dir=out_root / "cache",
        logs_dir=out_root / "logs",
        daily_paid_call_limit=cfg.daily_paid_call_limit,
    )
    pcfg.ensure_dirs()
    db.init_db(pcfg)
    # 上次中断的 sent 调用按 unknown 处理，不自动重发
    conn = db.connect(pcfg)
    try:
        conn.execute(
            "UPDATE api_calls SET state='unknown', finished_at=? "
            "WHERE state='sent' AND finished_at IS NULL",
            (now_iso(),),
        )
        conn.commit()
    finally:
        conn.close()

    jobs = []
    for sku in sku_dirs:
        images = list_images(sku / "待换脸图")
        if args.limit_per_sku > 0:
            images = images[: args.limit_per_sku]
        for src in images:
            tid = zlib.crc32(f"{sku.name}/{src.name}".encode("utf-8")) & 0x7FFFFFFF
            jobs.append((tid, src, sku))
    if args.only.strip():
        wanted = {x.strip() for x in args.only.split(",") if x.strip()}
        jobs = [
            (tid, src, sku) for tid, src, sku in jobs
            if src.name in wanted or src.stem in wanted
        ]
    print(f"source={source}\nfront={front}\nimages={len(jobs)}")
    if args.dry_run:
        for tid, src, sku in jobs:
            print(f"{sku.name}/{src.name} tid={tid}")
        return 0

    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(
                process_image, cfg, pcfg, tid, src, front, sku,
                out_root, args.out_name, args.force, args.retry_manual,
                args.retry_failed,
            ): (tid, src, sku)
            for tid, src, sku in jobs
        }
        for future in as_completed(futures):
            tid, src, sku = futures[future]
            try:
                item = future.result()
            except Exception as exc:  # noqa: BLE001
                item = {
                    "sku": sku.name, "source": str(src), "name": src.name,
                    "task_id": tid, "status": "error", "error": str(exc),
                }
            results.append(item)
            print(
                f"{sku.name}/{src.name}: {item.get('status')} {item.get('error', '')}",
                flush=True,
            )

    results.sort(key=lambda x: (x.get("sku", ""), x.get("name", "")))
    for sku in sku_dirs:
        items = [x for x in results if x.get("sku") == sku.name]
        _save(out_root / "manifest" / f"{sku.name}.json", {
            "generated_at": now_iso(),
            "pass": sum(1 for x in items if x.get("status") == "pass"),
            "manual": sum(1 for x in items if x.get("status") == "manual"),
            "unknown": sum(1 for x in items if x.get("status") == "unknown"),
            "failed": sum(1 for x in items if x.get("status") in ("failed", "error")),
            "items": items,
        })
    _save(out_root / "summary.json", {
        "generated_at": now_iso(), "front": str(front),
        "total": len(results),
        "pass": sum(1 for x in results if x.get("status") == "pass"),
        "manual": sum(1 for x in results if x.get("status") == "manual"),
        "unknown": sum(1 for x in results if x.get("status") == "unknown"),
        "results": results,
    })
    print(f"done {len(results)} pass={sum(1 for x in results if x.get('status') == 'pass')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
