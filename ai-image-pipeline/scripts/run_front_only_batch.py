#!/usr/bin/env python3
"""正面生成脸 + A/B/C 三阶段批量跑（5 并发）。

A：正面生成脸 + 模特图 + 衣服图 -> 一次出图
B：短提示词换脸 -> 衣服图；换脸失败用加强版重试
C：B 出图丢脸时，对 B 成品再做一次换脸
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import api88, db
from app.config import Config, load_config
from app.face_gen import (
    build_defer_b_plan, build_variant_plan, clean_pass, describe_face,
    failed_items, face_passed, generate_synthetic_face, pick_face_inputs,
    qc_swapped_base, qc_synthetic_face, run_pilot_qc, run_variant_generate,
    synth_face_ok,
)
from app.oneshot import build_face_first_prompt, build_one_shot_prompt, front_face, task_faces
from app.prompts import build_chat_body, read_prompt_file
from app.qc import run_qc
from app.util import atomic_write, best_aspect_ratio, now_iso

SHORT_SWAP = "【请务必生成一张符合以下描述的图像】，将【图1】中人物改为【图2】的人物。"
STRONG_SWAP = (
    "【请务必生成一张符合以下描述的图像】，将【图1】中人物改为【图2】的人物。"
    "必须把图1的脸替换成图2的人脸，不能保留原模特的五官、脸型、肤色。"
    "保持图1的发型、衣服、姿势、背景、光线、构图、画幅不变。"
)


def _prod(cfg: Config) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{cfg.db_path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return conn


def _pilot(cfg: Config) -> sqlite3.Connection:
    conn = db.connect(cfg)
    conn.execute("PRAGMA foreign_keys=OFF")
    return conn


def _query_unknown(db_path: Path, tid: int, stages: tuple[str, ...] | None = None):
    if not Path(db_path).is_file():
        return []
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        sql = (
            "SELECT DISTINCT u.stage FROM api_calls u "
            "WHERE u.task_id=? AND u.state='unknown' "
            "AND NOT EXISTS ("
            "  SELECT 1 FROM api_calls s WHERE s.task_id=u.task_id "
            "  AND s.stage=u.stage AND s.state='succeeded'"
            ")"
        )
        args: list = [tid]
        if stages:
            sql += f" AND u.stage IN ({','.join('?' for _ in stages)})"
            args.extend(stages)
        return [r["stage"] for r in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def _blocked_unknown(
    cfg: Config, tid: int, stage: str,
    extra_dbs: tuple[Path, ...] = (), allow_unknown: bool = False,
) -> bool:
    """同一阶段只有 unknown、没有成功记录时阻断；外部旧库可由 --allow-unknown-retry 放行。"""
    if _query_unknown(cfg.db_path, tid, (stage,)):
        return True
    if allow_unknown:
        return False
    return any(_query_unknown(db, tid, (stage,)) for db in extra_dbs)


def _swap(
    conn, cfg: Config, task, base: str, synth: Path, out: Path, prompt: str,
    stage: str, face_first: bool = False,
) -> tuple[Path | None, api88.ApiResult]:
    images = [str(synth), base] if face_first else [base, str(synth)]
    body = build_chat_body(
        cfg, cfg.image_model, prompt, images,
        image_resolution=cfg.image_resolution,
        aspect_ratio=best_aspect_ratio(base),
    )
    result = api88.paid_chat(
        conn, cfg, task_id=task["id"], stage=stage, attempt=0,
        model=cfg.image_model, body=body, expect="image",
    )
    if result.state != "succeeded" or not result.image:
        return None, result
    atomic_write(out, result.image)
    return out, result


def _save(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(path, json.dumps(obj or {}, ensure_ascii=False, indent=2).encode())


def _load(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _face_used_path(task_dir: Path) -> Path:
    return task_dir / "face_used.json"


def _process_skip_face(
    conn, cfg: Config, task, prompts: dict, task_dir: Path,
    force: bool, extra_dbs: tuple[Path, ...], allow_unknown: bool,
) -> dict:
    result = {"id": task["id"], "status": "error", "error": "", "skip_face": True}
    task_dir.mkdir(parents=True, exist_ok=True)
    out = task_dir / "variantA.png"
    qc_path = task_dir / "variantA_qc.json"
    qc = _load(qc_path)
    if qc and not force and clean_pass(qc):
        result.update(status="A_clean", A={
            "face_pass": True, "clean": True, "failed": [],
        })
        return result
    if not (out.is_file() and qc and not force):
        if _blocked_unknown(cfg, task["id"], "batch_a_skipface", extra_dbs, allow_unknown):
            result.update(status="unknown_billing", error="skip_face A unknown")
            return result
        prompt = prompts.get("one_shot_prompt") or ""
        plan = prompts.get("reference_plan") or []
        out, call = run_variant_generate(
            conn, cfg, task, prompt, plan, out, stage="batch_a_skipface",
        )
        if not out and call.state == "failed_known":
            out, call = run_variant_generate(
                conn, cfg, task, prompt, plan, out,
                stage="batch_a_skipface", attempt=1,
            )
        if not out:
            result.update(status="skipface_failed", error=f"{call.state} {call.error}")
            return result
        fake = dict(task)
        fake["final_path"] = str(out)
        ok, qc = run_qc(conn, cfg, fake)
        if not ok:
            err = getattr(qc, "error", "") or str(qc)
            result.update(status="skipface_qc_failed", error=err)
            return result
        _save(qc_path, qc)
    result["A"] = {
        "face_pass": face_passed(qc),
        "clean": clean_pass(qc),
        "failed": failed_items(qc),
    }
    result["status"] = "A_clean" if clean_pass(qc) else "A_fail"
    return result


def process(
    cfg: Config, pcfg: Config, tid: int, out_dir: Path, force: bool = False,
    real_face_fallback: bool = False,
    extra_unknown_dbs: tuple[Path, ...] = (),
    allow_unknown: bool = False,
) -> dict:
    result = {"id": tid, "status": "error", "error": ""}
    defer = bool(getattr(pcfg, "face_defer", False))
    result["face_defer"] = defer
    prod = _prod(cfg)
    conn = _pilot(pcfg)
    try:
        task = prod.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        if not task:
            result["error"] = "任务不存在"
            return result
        prompts = json.loads(task["prompt_json"] or "{}")
        plan = prompts.get("reference_plan") or []
        faces = json.loads(task["face_paths"] or "[]")
        if not allow_unknown:
            prior = []
            for db_path in extra_unknown_dbs:
                prior.extend(_query_unknown(db_path, tid))
            if prior:
                result.update(status="prior_unknown", error=f"旧 unknown: {sorted(set(prior))}")
                return result
        task_dir = out_dir / "artifacts" / f"task_{tid}"
        task_dir.mkdir(parents=True, exist_ok=True)
        if prompts.get("skip_face"):
            return _process_skip_face(
                conn, pcfg, task, prompts, task_dir, force,
                extra_unknown_dbs, allow_unknown,
            )
        if len(plan) < 2 or plan[0].get("kind") != "model" or plan[1].get("kind") != "face":
            result["error"] = "reference_plan 不合法"
            return result

        # 断点续跑：已有通过的 A/B/C 直接复用
        a_existing = _load(task_dir / "variantA_qc.json")
        b_existing = _load(task_dir / "variantB_qc.json")
        c_existing = _load(task_dir / "variantC_qc.json")
        if not force:
            if defer:
                # defer：只要换衣成品在，就视为生成完成；脸上由 finalize 统一换。
                if (task_dir / "variantB.png").is_file():
                    result["B"] = {"generated": True}
                    result["status"] = "B_generated"
                    return result
            else:
                if c_existing:
                    result["C"] = {"face_pass": face_passed(c_existing),
                                   "clean": clean_pass(c_existing),
                                   "failed": failed_items(c_existing)}
                    result["status"] = "C_clean" if result["C"]["clean"] else "C_fail"
                    return result
                if b_existing:
                    result["B"] = {"face_pass": face_passed(b_existing),
                                   "clean": clean_pass(b_existing),
                                   "failed": failed_items(b_existing)}
                    if result["B"]["clean"]:
                        result["status"] = "B_clean"
                        return result
                    if result["B"]["face_pass"]:
                        result["status"] = "B_regression"
                        return result
                if a_existing:
                    result["A"] = {"face_pass": face_passed(a_existing),
                                   "clean": clean_pass(a_existing),
                                   "failed": failed_items(a_existing)}
                    if result["A"]["clean"]:
                        result["status"] = "A_clean"
                        return result

        # 0) 身份策略：real_front 直接用项目正面真实脸，不生成合成脸
        real_front_mode = getattr(pcfg, "face_policy", "real_front") == "real_front"
        real_face = front_face(faces)
        face_used = _load(_face_used_path(task_dir))
        if real_front_mode:
            if not real_face or not Path(real_face).is_file():
                result.update(status="synth_failed", error="没有正面真实脸")
                return result
            face_used = {
                "mode": "real", "path": str(real_face),
                "reason": "policy_real_front", "view": "正面",
            }
            _save(_face_used_path(task_dir), face_used)
            result["face_mode"] = "real"
        used_real = real_front_mode or (
            real_face_fallback
            and face_used.get("mode") == "real"
            and Path(str(face_used.get("path") or "")).is_file()
        )
        desc_path = task_dir / "describe.json"
        desc = {}
        try:
            desc = json.loads(desc_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            desc = {}
        if not desc and not used_real:
            if _blocked_unknown(pcfg, tid, "pilot_face_describe", extra_unknown_dbs, allow_unknown):
                if real_face_fallback and real_face:
                    desc = {"head_angle": prompts.get("face_view") or "正面"}
                    used_real = True
                    result["describe_fallback"] = "unknown"
                else:
                    result.update(status="unknown_billing", error="描述 unknown")
                    return result
            else:
                desc, call = describe_face(conn, pcfg, task)
                if not desc:
                    if real_face_fallback and real_face:
                        desc = {"head_angle": prompts.get("face_view") or "正面"}
                        used_real = True
                        result["describe_fallback"] = f"{call.state} {call.error}"
                    else:
                        result.update(status="describe_failed", error=f"{call.state} {call.error}")
                        return result
                else:
                    _save(desc_path, desc)
        if not desc:
            desc = {"head_angle": prompts.get("face_view") or "正面"}
        result["head_angle"] = desc.get("head_angle", "")

        # 2) 正面生成脸；失败/质检不过时回退正面真实脸
        face_mode = "real" if used_real else "synthetic"
        synth = None
        if used_real:
            synth_path = str(face_used.get("path") or real_face)
            if not synth_path:
                result.update(status="synth_failed", error="没有可回退的正面人脸")
                return result
            synth = Path(synth_path)
            if not face_used:
                face_used = {
                    "mode": "real", "path": str(synth),
                    "reason": result.get("describe_fallback") or "describe_failed",
                    "view": desc.get("head_angle", ""),
                }
                _save(_face_used_path(task_dir), face_used)
            result["face_mode"] = "real"
            result["synth_fallback"] = face_used.get("reason", "resume_real")
        else:
            if _blocked_unknown(
                pcfg, tid, "pilot_face_generate", extra_unknown_dbs, allow_unknown,
            ) or _blocked_unknown(
                pcfg, tid, "pilot_face_generate_qc", extra_unknown_dbs, allow_unknown,
            ):
                if real_face_fallback and real_face:
                    synth = Path(real_face)
                    used_real = True
                    face_mode = "real"
                    result["synth_fallback"] = "unknown"
                    _save(_face_used_path(task_dir), {
                        "mode": "real", "path": str(synth),
                        "reason": "synth_unknown", "view": desc.get("head_angle", ""),
                    })
                else:
                    result.update(status="unknown_billing", error="生成脸 unknown")
                    return result

        if not used_real:
            front = pick_face_inputs(
                faces, prompts.get("generation_face"), desc.get("head_angle", ""),
                front_only=True,
            )
            if not front:
                result.update(status="synth_failed", error="没有正面人脸")
                return result
            synth = task_dir / "synthetic_face_front.png"
            synth_qc = _load(task_dir / "synthetic_qc.json")
            if not (not force and synth.is_file() and synth_qc and synth_face_ok(synth_qc)):
                synth, call = generate_synthetic_face(
                    conn, pcfg, task, desc, front, synth,
                    prompt_file="pilot/face_generate_angle.md",
                )
                if not synth and call.state == "failed_known":
                    synth, call = generate_synthetic_face(
                        conn, pcfg, task, desc, front, synth,
                        attempt=1, prompt_file="pilot/face_generate_angle.md",
                    )
                if not synth:
                    if real_face_fallback and real_face:
                        synth = Path(real_face)
                        used_real = True
                        face_mode = "real"
                        result["synth_fallback"] = f"{call.state} {call.error}"
                        _save(_face_used_path(task_dir), {
                            "mode": "real", "path": str(synth),
                            "reason": "synth_failed", "view": desc.get("head_angle", ""),
                        })
                    else:
                        result.update(status="synth_failed", error=f"{call.state} {call.error}")
                        return result
                else:
                    synth_qc, call = qc_synthetic_face(
                        conn, pcfg, task, synth, front, desc, template=True,
                    )
                    _save(task_dir / "synthetic_qc.json", synth_qc or {"error": call.error})
                    result["synth"] = {
                        "gate": (synth_qc or {}).get("identity_gate"),
                        "score": (synth_qc or {}).get("identity_score"),
                    }
                    if not synth_face_ok(synth_qc):
                        if real_face_fallback and real_face:
                            synth = Path(real_face)
                            used_real = True
                            face_mode = "real"
                            result["synth_fallback"] = "synth_qc_failed"
                            _save(_face_used_path(task_dir), {
                                "mode": "real", "path": str(synth),
                                "reason": "synth_qc_failed", "view": desc.get("head_angle", ""),
                            })
                        else:
                            result.update(status="synth_qc_failed", error="正面生成脸质检未通过")
                            return result
            if not used_real and synth and synth.is_file():
                _save(_face_used_path(task_dir), {
                    "mode": "synthetic", "path": str(synth),
                    "reason": "", "view": desc.get("head_angle", ""),
                })
        result["face_mode"] = face_mode
        result["used_face"] = str(synth)

        # 方案1：预生成的糊脸模特图，只作为换脸底图
        masked_model: Path | None = None
        if not defer and getattr(pcfg, "mask_model_face", False):
            masked_model = pcfg.run_dir / "masked_models" / f"task_{tid}.jpg"
            if not masked_model.is_file():
                result.update(
                    status="mask_missing",
                    error=f"缺少糊脸底图 {masked_model}；先跑 scripts/prepare_masked_models.py",
                )
                return result
            result["masked_model"] = str(masked_model)

        # 3) A
        plan_view = "正面" if face_mode == "real" else desc.get("head_angle", "")
        prompt_view = desc.get("head_angle", "") or "正面"
        face_first = real_front_mode
        a_plan = build_variant_plan(
            plan, str(synth), plan_view, synthetic=(face_mode == "synthetic"),
            face_first=face_first,
        )
        analysis = {
            "garment_keywords": prompts.get("garment_keywords") or {},
            "length_hint": prompts.get("length_hint") or {},
        }
        if face_first:
            a_prompt = build_face_first_prompt(
                pcfg, task, a_plan, analysis, face_view=prompt_view,
            ) or prompts.get("one_shot_prompt", "")
        else:
            a_prompt = build_one_shot_prompt(
                task, a_plan, analysis, face_view=prompt_view,
            ) or prompts.get("one_shot_prompt", "")
        a_out = task_dir / "variantA.png"
        a_path = a_out
        if defer or not getattr(pcfg, "try_variant_a", True):
            result["A"] = {"skipped": True}
        elif a_existing and not force:
            pass  # 已有 A 结果，直接进入 B/C
        elif _blocked_unknown(pcfg, tid, "batch_a"):
            result["A"] = {"face_pass": False, "clean": False, "error": "A unknown"}
        else:
            a_path, call = run_variant_generate(
                conn, pcfg, task, a_prompt, a_plan, a_out, stage="batch_a",
                aspect_path=task["model_path"] if face_first else None,
            )
            if not a_path and call.state == "failed_known":
                a_path, call = run_variant_generate(
                    conn, pcfg, task, a_prompt, a_plan, a_out,
                    stage="batch_a", attempt=1,
                    aspect_path=task["model_path"] if face_first else None,
                )
            if not a_path:
                result["A"] = {"face_pass": False, "clean": False, "error": f"{call.state} {call.error}"}
            else:
                a_qc, call = run_pilot_qc(conn, pcfg, task, a_path, "batch_a")
                _save(task_dir / "variantA_qc.json", a_qc or {"error": call.error})
                result["A"] = {
                    "face_pass": face_passed(a_qc),
                    "clean": clean_pass(a_qc),
                    "failed": failed_items(a_qc),
                }
        if (result.get("A") or {}).get("clean"):
            result["status"] = "A_clean"
            return result

        # 4) B：mask_model_face 时直接用糊脸底图换衣，最后统一换脸；
        #    否则先短换脸 -> 失败加强 -> 换衣
        swapped = task_dir / "swapped_short.png"
        swap_qc = {}
        swap_base = str(masked_model) if masked_model else task["model_path"]
        if face_first:
            swap_file = (
                "pilot/face_swap_face_first_masked.md"
                if masked_model else "pilot/face_swap_face_first.md"
            )
            swap_prompt = read_prompt_file(pcfg, swap_file)
            strong_prompt = (
                swap_prompt
                + "\n\n加强要求：必须把图2 的脸完整替换成图1 的人脸，不得保留原模特五官、"
                "脸型、肤色；保持图2 的发型、衣服、姿势、背景、光线、构图、画幅不变。"
            )
        else:
            swap_prompt, strong_prompt = SHORT_SWAP, STRONG_SWAP
        if defer:
            result["swap"] = {"deferred": "face_defer：跳过换脸，底图用模特原图"}
        elif masked_model:
            result["swap"] = {"skipped": "mask_model_face：换衣后统一换脸"}
        else:
            for prompt, stage, path in (
                (swap_prompt, "batch_swap_short", swapped),
                (strong_prompt, "batch_swap_strong", task_dir / "swapped_strong.png"),
            ):
                if _blocked_unknown(pcfg, tid, stage):
                    result["swap"] = {"stage": stage, "error": "unknown，不自动重试"}
                    continue
                out, call = _swap(
                    conn, pcfg, task, swap_base, synth, path, prompt, stage,
                    face_first=face_first,
                )
                if not out and call.state == "unknown":
                    result.update(
                        status="B_failed",
                        error=f"换脸 unknown，不自动重发: {call.error}",
                    )
                    return result
                if not out and call.state == "failed_known":
                    out, call = _swap(
                        conn, pcfg, task, swap_base, synth, path, prompt, stage,
                        face_first=face_first,
                    )
                if not out:
                    result["swap"] = {"stage": stage, "error": f"{call.state} {call.error}"}
                    continue
                swap_qc, call = qc_swapped_base(conn, pcfg, task, out, synth)
                _save(task_dir / f"swap_qc_{stage}.json", swap_qc or {"error": call.error})
                result["swap"] = {
                    "stage": stage,
                    "face_is_target": (swap_qc or {}).get("face_is_target"),
                    "face_not_masked": (swap_qc or {}).get("face_not_masked"),
                    "clothes_preserved": (swap_qc or {}).get("clothes_preserved"),
                    "background_preserved": (swap_qc or {}).get("background_lighting_preserved"),
                    "overall": (swap_qc or {}).get("overall"),
                }
                if (swap_qc or {}).get("face_is_target") == "pass":
                    swapped = out
                    break
            else:
                result.update(status="B_failed", error="短/加强换脸都没有换成目标人脸")
                return result

        if defer:
            b_base = str(task["model_path"])
            b_plan = build_defer_b_plan(
                plan, str(synth), plan_view, b_base,
                synthetic=(face_mode == "synthetic"), face_first=face_first,
            )
        else:
            b_base = str(masked_model) if masked_model else str(swapped)
            b_plan = build_variant_plan(
                plan, str(synth), plan_view, base_path=b_base,
                synthetic=(face_mode == "synthetic"), face_first=face_first,
                base_label=("底图（面部已模糊；用图1 重建）" if masked_model else ""),
            )
            if face_first:
                # 实测：脸+换脸底图+14/9 张服装参考会触发上游 500，6 张稳定
                b_plan = b_plan[:6]
        if face_first:
            b_prompt = build_face_first_prompt(
                pcfg, task, b_plan, analysis, face_view=prompt_view,
            ) or prompts.get("one_shot_prompt", "")
            if masked_model and not defer and b_prompt:
                b_prompt += (
                    "\n\n# 面部占位\n图2 的面部是占位模糊，不是妆容；必须用图1 的人脸完整重建，"
                    "不得保留模糊、马赛克、色块或遮挡。"
                )
        else:
            b_prompt = build_one_shot_prompt(
                task, b_plan, analysis, face_view=prompt_view,
            ) or prompts.get("one_shot_prompt", "")
        b_out = task_dir / "variantB.png"
        b_path = b_out
        if _blocked_unknown(pcfg, tid, "batch_b"):
            result.update(status="B_failed", error="B unknown")
            return result
        b_path, call = run_variant_generate(
            conn, pcfg, task, b_prompt, b_plan, b_out,
            stage="batch_b", preserve_face=(not masked_model and not defer),
            aspect_path=b_base if face_first else None,
        )
        if not b_path and call.state == "failed_known":
            b_path, call = run_variant_generate(
                conn, pcfg, task, b_prompt, b_plan, b_out,
                stage="batch_b", attempt=1, preserve_face=(not masked_model and not defer),
                aspect_path=b_base if face_first else None,
            )
        if not b_path:
            result.update(status="B_failed", error=f"{call.state} {call.error}")
            return result
        if defer:
            # defer：换衣成品已出；不跑中间 QC，最终验收由 finalize/inswapper 统一做。
            result["B"] = {"generated": True}
            result["status"] = "B_generated"
            return result
        b_qc, call = run_pilot_qc(conn, pcfg, task, b_path, "batch_b")
        _save(task_dir / "variantB_qc.json", b_qc or {"error": call.error})
        result["B"] = {
            "face_pass": face_passed(b_qc),
            "clean": clean_pass(b_qc),
            "failed": failed_items(b_qc),
        }
        if not masked_model:
            if result["B"]["clean"]:
                result["status"] = "B_clean"
                return result
            if result["B"]["face_pass"]:
                result["status"] = "B_regression"
                return result
        else:
            # 1C：衣服阶段完成后再统一换脸，不因 B 的 face_identity 提前返回
            result["B"]["forced_c"] = True

        # 5) C：B 出图丢脸，对 B 成品再做一次强换脸
        if _blocked_unknown(pcfg, tid, "batch_post_swap"):
            result.update(status="C_failed", error="C swap unknown")
            return result
        c_out = task_dir / "post_swap.png"
        c_swap = c_out
        c_swap, call = _swap(
            conn, pcfg, task, str(b_path), synth, c_out, strong_prompt,
            "batch_post_swap", face_first=face_first,
        )
        if not c_swap and call.state == "failed_known":
            c_swap, call = _swap(
                conn, pcfg, task, str(b_path), synth, c_out, strong_prompt,
                "batch_post_swap", face_first=face_first,
            )
        if not c_swap:
            result.update(status="C_failed", error=f"{call.state} {call.error}")
            return result
        fake = dict(task)
        fake["model_path"] = str(b_path)
        c_swap_qc, call = qc_swapped_base(conn, pcfg, fake, c_swap, synth)
        _save(task_dir / "post_swap_qc.json", c_swap_qc or {"error": call.error})
        result["C_swap"] = {
            "face_is_target": (c_swap_qc or {}).get("face_is_target"),
            "overall": (c_swap_qc or {}).get("overall"),
        }
        if (c_swap_qc or {}).get("face_is_target") != "pass":
            result.update(status="C_failed", error="后换脸仍不是目标人脸")
            return result
        c_qc, call = run_pilot_qc(conn, pcfg, task, c_swap, "batch_c")
        _save(task_dir / "variantC_qc.json", c_qc or {"error": call.error})
        result["C"] = {
            "face_pass": face_passed(c_qc),
            "clean": clean_pass(c_qc),
            "failed": failed_items(c_qc),
        }
        result["status"] = "C_clean" if result["C"]["clean"] else "C_fail"
        return result
    except Exception as exc:  # noqa: BLE001
        result.update(status="error", error=str(exc))
        return result
    finally:
        conn.close()
        prod.close()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument(
        "--ids",
        default="26,28,39,42,58,61,63,64,69,71,72,76,83,84,85,86,90,102,103,113,117,123,125,127,131,140,144,147,152,156",
    )
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--out-dir", default="run/project_12.8/front_only_batch30")
    parser.add_argument("--real-face-fallback", action="store_true")
    parser.add_argument("--daily-limit", type=int, default=None)
    parser.add_argument("--unknown-db", action="append", default=[])
    parser.add_argument("--allow-unknown-retry", default="")
    parser.add_argument(
        "--face-defer", dest="face_defer", action="store_true", default=None,
        help="只生成换衣成品，不做 API 换脸/中间 QC；脸交给 finalize/inswapper",
    )
    parser.add_argument(
        "--no-face-defer", dest="face_defer", action="store_false", default=None,
        help="恢复旧的 B-1/C 换脸流程",
    )
    args = parser.parse_args()

    cfg = load_config(args.config)
    out_dir = Path(args.out_dir)
    pcfg = replace(
        cfg,
        db_path=out_dir / "pilot.db",
        artifacts_dir=out_dir / "artifacts",
        cache_dir=out_dir / "cache",
        logs_dir=out_dir / "logs",
        daily_paid_call_limit=(
            args.daily_limit if args.daily_limit is not None
            else cfg.daily_paid_call_limit
        ),
    )
    if args.face_defer is not None:
        pcfg = replace(pcfg, face_defer=args.face_defer)
    pcfg.ensure_dirs()
    db.init_db(pcfg)
    ids = [int(x) for x in args.ids.split(",") if x.strip()]
    allow_ids = {
        int(x) for x in args.allow_unknown_retry.split(",") if x.strip()
    }
    extra_dbs = tuple(Path(x) for x in args.unknown_db)
    results = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {
            pool.submit(
                process, cfg, pcfg, tid, out_dir, False,
                args.real_face_fallback, extra_dbs, tid in allow_ids,
            ): tid
            for tid in ids
        }
        for future in as_completed(futures):
            tid = futures[future]
            try:
                item = future.result()
            except Exception as exc:  # noqa: BLE001
                item = {"id": tid, "status": "error", "error": str(exc)}
            results.append(item)
            print(
                f"task {tid}: {item.get('status')} synth={item.get('synth')} "
                f"A={item.get('A')} B={item.get('B')} C={item.get('C')} {item.get('error','')}",
                flush=True,
            )
    results.sort(key=lambda x: x.get("id", 0))
    summary = {
        "generated_at": now_iso(), "ids": ids,
        "face_defer": bool(getattr(pcfg, "face_defer", False)),
        "results": results,
    }
    _save(out_dir / "summary.json", summary)
    ok = sum(1 for x in results if x.get("status") in ("A_clean", "B_clean", "C_clean"))
    generated = sum(1 for x in results if x.get("status") == "B_generated")
    print(f"done {len(results)} clean={ok} generated={generated} -> {out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
