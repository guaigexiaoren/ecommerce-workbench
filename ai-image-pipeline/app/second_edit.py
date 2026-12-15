"""审核台二次处理：去水印（图片编辑模型）/ 换人脸（本地 inswapper）。"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from pathlib import Path

from . import api88
from .config import Config
from .prompts import build_chat_body
from .util import atomic_write, best_aspect_ratio, save_jpeg_atomic

log = logging.getLogger(__name__)

ACTIONS = ("去水印", "换人脸")
ROOT = Path(__file__).resolve().parent.parent
WATERMARK_PROMPT = (
    "Remove ALL white text at the bottom edge, including every letter of the brand name "
    "and the season/year (2025 or 2026), and remove the small circular logo near the shoe. "
    "Erase all letters completely; do not leave partial letters. Reconstruct the background "
    "naturally. Keep the person, clothing, pose, background, crop and lighting exactly "
    "unchanged. Output one photorealistic image."
)


def parse_actions(note: str | None) -> list[str]:
    tokens = [
        x for x in re.split(r"[\s_，,、/]+", str(note or "").strip()) if x
    ]
    return [action for action in ACTIONS if action in tokens]


def _watermark(conn, cfg: Config, task, source: Path, out: Path) -> api88.ApiResult:
    body = build_chat_body(
        cfg, cfg.watermark_model, WATERMARK_PROMPT, [str(source)],
        image_resolution=cfg.image_resolution,
        aspect_ratio=best_aspect_ratio(source),
    )
    result = api88.paid_chat(
        conn, cfg,
        task_id=task["id"], stage="watermark_remove", attempt=task["attempt"],
        model=cfg.watermark_model, body=body, expect="image",
    )
    if result.state != "succeeded" or not result.image:
        return result
    if out.suffix.lower() in (".jpg", ".jpeg"):
        save_jpeg_atomic(out, result.image)
    else:
        atomic_write(out, result.image)
    return result


def _swap(cfg: Config, task, source: Path, out: Path) -> tuple[bool, str]:
    if not cfg.config_path:
        return False, "缺少配置文件路径，无法定位项目人脸"
    cmd = [
        sys.executable, str(ROOT / "scripts" / "swap_one.py"),
        "--config", str(cfg.config_path),
        "--image", str(source), "--out", str(out),
        "--project", str(task["project"]),
        "--sku", str(task["sku"]),
        "--stem", Path(task["model_path"]).stem,
    ]
    try:
        proc = subprocess.run(
            cmd, cwd=str(ROOT), text=True, capture_output=True, timeout=300,
        )
    except subprocess.TimeoutExpired:
        return False, "本地换脸超时"
    if proc.returncode != 0 or not out.is_file():
        error = ""
        for line in reversed((proc.stdout or "").splitlines()):
            try:
                data = json.loads(line)
            except ValueError:
                continue
            error = str(data.get("error") or data.get("status") or "")
            break
        return False, error or (proc.stderr or "本地换脸失败")[-300:]
    return True, ""


def run_second_edit(conn, cfg: Config, task) -> tuple[bool, api88.ApiResult, Path | None]:
    actions = parse_actions(task["review_note"])
    if not actions:
        return False, api88.ApiResult(
            state="failed_known",
            error="二次处理没有识别到动作（支持：去水印 / 换人脸）",
        ), None
    raw = task["final_path"]
    source = Path(raw) if raw else None
    if not source or not source.is_file():
        return False, api88.ApiResult(
            state="failed_known", error="当前成品不存在，无法二次处理",
        ), None

    work = Path(cfg.artifacts_dir) / str(task["id"])
    work.mkdir(parents=True, exist_ok=True)
    current = source
    if "去水印" in actions:
        out = work / f"second_a{task['attempt']}_wm.jpg"
        result = _watermark(conn, cfg, task, current, out)
        if result.state != "succeeded" or not out.is_file():
            return False, result, None
        current = out
    if "换人脸" in actions:
        out = work / f"second_a{task['attempt']}_face.jpg"
        ok, error = _swap(cfg, task, current, out)
        if not ok:
            return False, api88.ApiResult(state="failed_known", error=error), None
        current = out
    model = cfg.watermark_model if "去水印" in actions else "local_inswapper"
    return True, api88.ApiResult(
        state="succeeded", model=model, ext=current.suffix.lstrip("."),
    ), current
