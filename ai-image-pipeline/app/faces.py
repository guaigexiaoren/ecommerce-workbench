"""换脸参考选择：判断模特脸是否可见，并挑一张角度最接近的人脸。"""
from __future__ import annotations

import logging
from pathlib import Path

from . import api88
from .config import Config
from .oneshot import (
    FRAMING_LOWER, FRAMING_UNKNOWN, front_face, normalize_framing, task_faces,
)
from .prompts import build_chat_body, read_prompt_file

log = logging.getLogger(__name__)

FACE_SELECT_TAG = "[TASK:FACE_SELECT]"
MAX_SELECT_FACES = 12


def _framing_fields(obj: dict | None, face_visible: bool, confidence: str) -> tuple[str, str, str]:
    if not isinstance(obj, dict):
        return FRAMING_UNKNOWN, "", "low"
    framing = normalize_framing(obj.get("model_framing"))
    note = str(obj.get("model_framing_note") or "").strip()
    framing_confidence = str(obj.get("model_framing_confidence") or confidence or "low")
    if framing_confidence not in ("high", "medium", "low"):
        framing_confidence = "low"
    # 有正脸却判成下装局部，说明构图分类不可信
    if face_visible and framing == FRAMING_LOWER:
        framing = FRAMING_UNKNOWN
    return framing, note, framing_confidence


def _fallback(faces: list[str], reason: str, result: api88.ApiResult | None = None) -> dict:
    return {
        "visible": True,
        "swappable": True,
        "path": front_face(faces),
        "view": "正面",
        "confidence": "low",
        "model_framing": FRAMING_UNKNOWN,
        "model_framing_note": "",
        "model_framing_confidence": "low",
        "reason": reason,
        "result": result,
        "warning": reason,
    }


def select_generation_face(conn, cfg: Config, task) -> dict:
    """返回 visible/path/view/reason/result；失败时有正面图兜底。"""
    faces = task_faces(task)[:MAX_SELECT_FACES]
    model_path = task["model_path"]
    if not faces or not Path(model_path).exists():
        return {
            "visible": False, "swappable": False, "path": "", "view": "",
            "confidence": "low", "reason": "模特图或人脸图不存在",
            "model_framing": FRAMING_UNKNOWN, "model_framing_note": "",
            "model_framing_confidence": "low",
            "result": None, "warning": "",
        }
    if cfg.prompt_mode != "ai" or not cfg.api_key:
        return _fallback(faces, "未启用视觉选脸，使用第一张正面人脸")

    text = f"{FACE_SELECT_TAG}\n{read_prompt_file(cfg, 'face_select.md')}"
    body = build_chat_body(cfg, cfg.llm_model, text, [model_path, *faces])
    result = api88.paid_chat(
        conn, cfg,
        task_id=task["id"], stage="face_select", attempt=task["attempt"],
        model=cfg.llm_model, body=body, expect="text",
    )
    if result.state != "succeeded":
        log.warning("选脸模型调用失败(%s)，使用正面人脸兜底", result.state)
        return _fallback(faces, f"选脸调用失败({result.state})，使用正面人脸兜底", result)

    obj = api88.extract_json(result.text)
    if not isinstance(obj, dict) or not isinstance(obj.get("face_visible"), bool):
        return _fallback(faces, "选脸结果无法解析，使用正面人脸兜底", result)

    view = str(obj.get("model_face_view") or "正面")
    confidence = str(obj.get("confidence") or "low")
    reason = str(obj.get("reason") or "")
    framing, framing_note, framing_confidence = _framing_fields(
        obj, bool(obj["face_visible"]), confidence
    )
    if not obj["face_visible"]:
        return {
            "visible": False, "swappable": False, "path": front_face(faces), "view": view,
            "confidence": confidence, "reason": reason or "模特图人脸不可见",
            "model_framing": framing, "model_framing_note": framing_note,
            "model_framing_confidence": framing_confidence,
            "result": result, "warning": "",
        }

    swappable = obj.get("face_swappable", True)
    if not isinstance(swappable, bool):
        swappable = str(swappable).strip().lower() not in ("false", "0", "no", "")

    try:
        idx = int(obj.get("best_face_index"))
    except (TypeError, ValueError):
        idx = 1
    # 图1 是模特图，人脸从图2 开始
    if idx < 2 or idx > len(faces) + 1:
        fallback = _fallback(faces, "选脸结果索引无效，使用正面人脸兜底", result)
        fallback.update({
            "model_framing": framing,
            "model_framing_note": framing_note,
            "model_framing_confidence": framing_confidence,
        })
        return fallback
    return {
        "visible": True,
        "swappable": swappable,
        "path": faces[idx - 2],
        "view": view,
        "confidence": confidence,
        "model_framing": framing,
        "model_framing_note": framing_note,
        "model_framing_confidence": framing_confidence,
        "reason": reason,
        "result": result,
        "warning": "",
    }
