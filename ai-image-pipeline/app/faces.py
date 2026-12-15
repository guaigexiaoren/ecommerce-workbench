"""换脸参考选择：判断模特脸是否可见，并挑一张角度最接近的人脸。"""
from __future__ import annotations

import logging
from pathlib import Path

from . import api88
from .config import Config
from .oneshot import front_face, task_faces
from .prompts import build_chat_body, read_prompt_file

log = logging.getLogger(__name__)

FACE_SELECT_TAG = "[TASK:FACE_SELECT]"
MAX_SELECT_FACES = 12


def _fallback(faces: list[str], reason: str, result: api88.ApiResult | None = None) -> dict:
    return {
        "visible": True,
        "swappable": True,
        "glasses": "unknown",
        "eyes_visible": True,
        "path": front_face(faces),
        "view": "正面",
        "confidence": "low",
        "reason": reason,
        "result": result,
        "warning": reason,
        "background_description": "",
    }


def _mentions_sunglasses(reason: str) -> bool:
    text = (reason or "").lower()
    return "墨镜" in text or "sunglasses" in text


def keep_glasses_no_swap(face: dict) -> bool:
    """普通眼镜或眼睛不可见时保留原遮挡物；墨镜允许换脸并保留镜框。"""
    glasses = face.get("glasses")
    reason = str(face.get("reason") or "")
    if glasses == "sunglasses" or (
        glasses == "unknown" and _mentions_sunglasses(reason)
    ):
        return False
    if glasses == "eyeglasses":
        return True
    if not face.get("eyes_visible", True):
        return True
    # 兼容旧版选脸响应：没返回 glasses 字段，但 reason 明确提到遮挡。
    return (
        glasses == "unknown"
        and not face.get("swappable", True)
        and any(token in reason for token in ("眼镜", "遮挡"))
    )


def select_generation_face(conn, cfg: Config, task) -> dict:
    """返回 visible/path/view/reason/result；失败时有正面图兜底。"""
    faces = task_faces(task)[:MAX_SELECT_FACES]
    model_path = task["model_path"]
    if not faces or not Path(model_path).exists():
        return {
            "visible": False, "swappable": False, "glasses": "unknown",
            "eyes_visible": False, "path": "", "view": "",
            "confidence": "low", "reason": "模特图或人脸图不存在",
            "result": None, "warning": "", "background_description": "",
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
    background_description = str(obj.get("background_description") or "").strip()
    glasses = str(obj.get("glasses") or "unknown").strip().lower()
    if glasses not in ("none", "sunglasses", "eyeglasses", "unknown"):
        glasses = "unknown"
    if glasses == "unknown" and _mentions_sunglasses(reason):
        glasses = "sunglasses"
    eyes_visible = obj.get("eyes_visible")
    if not isinstance(eyes_visible, bool):
        eyes_visible = True
    if not obj["face_visible"]:
        return {
            "visible": False, "swappable": False, "glasses": glasses,
            "eyes_visible": eyes_visible, "path": front_face(faces), "view": view,
            "confidence": confidence, "reason": reason or "模特图人脸不可见",
            "result": result, "warning": "",
            "background_description": background_description,
        }

    swappable = obj.get("face_swappable", True)
    if not isinstance(swappable, bool):
        swappable = str(swappable).strip().lower() not in ("false", "0", "no", "")
    if glasses == "sunglasses":
        # 墨镜不再作为跳过换脸的理由；保留镜框，只换镜片后的五官和肤色。
        swappable = True

    try:
        idx = int(obj.get("best_face_index"))
    except (TypeError, ValueError):
        idx = 1
    # 图1 是模特图，人脸从图2 开始
    if idx < 2 or idx > len(faces) + 1:
        res = _fallback(faces, "选脸结果索引无效，使用正面人脸兜底", result)
        res["background_description"] = background_description
        return res
    return {
        "visible": True,
        "swappable": swappable,
        "glasses": glasses,
        "eyes_visible": eyes_visible,
        "path": faces[idx - 2],
        "view": view,
        "confidence": confidence,
        "reason": reason,
        "result": result,
        "warning": "",
        "background_description": background_description,
    }
