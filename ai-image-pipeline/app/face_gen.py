"""人脸前置生成/换脸的共用函数。

试点阶段由 scripts/pilot_face_generate.py 调用；通过后再接入主流水线。
所有付费调用都走 app.api88.paid_chat，账本/每日上限与现有逻辑一致。
"""
from __future__ import annotations

import json
import re
from pathlib import Path

from . import api88
from .config import Config
from .prompts import build_chat_body, read_prompt_file
from .qc import aggregate, apply_hard_checks, build_qc_text, parse_qc_json
from .util import atomic_write, best_aspect_ratio

_FACE_NAME_RE = re.compile(r"^(\d+)_(正面|左\d+|右\d+)_")
_ANGLE_LABEL_RE = re.compile(r"(左|右|left|right)[_-]?(\d+)", re.IGNORECASE)


def pick_angle_face(faces: list[str], yaw: float) -> str:
    """按模特 yaw 选同侧、角度最接近的人脸；正面任务用正面脸。"""
    from .oneshot import front_face

    front = front_face(faces)
    if abs(yaw) < 15:
        return front
    side = "右" if yaw > 0 else "左"
    target = abs(yaw)
    best = None
    for path in faces:
        match = _ANGLE_LABEL_RE.search(Path(path).name)
        if not match:
            continue
        label = match.group(1).lower()
        face_side = "右" if label in ("右", "right") else "左"
        if face_side != side:
            continue
        score = abs(int(match.group(2)) - target)
        if best is None or score < best[0]:
            best = (score, path)
    return best[1] if best else front

ANGLE_PROMPT_FILE = "pilot/face_generate_angle.md"

# 实测模板：一次只生成一个角度，只带一张正面参考图。
EXPRESSION_SENTENCES = {
    "中性": "自然中性表情，不刻意微笑",
    "微笑": "自然放松的微笑",
    "大笑": "自然大笑",
    "抿嘴": "双唇轻抿",
    "闭嘴": "嘴巴自然闭合",
    "张嘴": "嘴巴微张",
}
GAZE_SENTENCES = {
    "看镜头": "眼睛平视镜头",
    "看左": "视线看向画面左侧",
    "看右": "视线看向画面右侧",
    "看下": "视线自然向下",
    "看上": "视线自然向上",
    "闭眼": "双眼自然闭合",
    "其他": "视线自然，侧脸时看向人物面朝的方向",
}




def face_angle(path: str | Path) -> str:
    match = _FACE_NAME_RE.match(Path(path).name)
    return match.group(2) if match else ""


def _normalize_angle(text: str) -> str:
    """把 左侧30/右侧45/正面 归一成文件夹标签 左30/右45/正面。"""
    text = str(text or "").strip()
    match = re.search(r"(左|右)(?:侧)?(\d+)", text)
    if match:
        return f"{match.group(1)}{match.group(2)}"
    if "正面" in text or "正对" in text:
        return "正面"
    return ""


def pick_face_inputs(
    faces: list[str],
    selected: str | None,
    described_angle: str = "",
    max_inputs: int = 4,
    front_only: bool = False,
) -> list[str]:
    """角度锚点 + 选中脸 + 正面 + 同侧相邻角度；去重后最多 max_inputs 张。

    角度以视觉模型对模特图的描述为准（described_angle），因为文件夹文件名的
    左右命名和 VLM 的左右判断可能相反；选中文件只作为身份锚。
    """
    faces = [str(p) for p in faces if p]
    if not faces:
        return []
    selected = str(selected) if selected else faces[0]
    by_label: dict[str, str] = {}
    for path in faces:
        label = face_angle(path)
        if label and label not in by_label:
            by_label[label] = path

    if front_only:
        front = by_label.get("正面")
        return [front] if front else [selected]

    order: list[str] = []

    def add(path: str | None) -> None:
        if path and path not in order:
            order.append(path)

    anchor_label = _normalize_angle(described_angle)
    add(by_label.get(anchor_label))
    add(selected)
    add(by_label.get("正面"))
    match = re.match(r"(左|右)(\d+)", anchor_label)
    if match:
        side = match.group(1)
        for deg in (30, 45, 60, 90):
            add(by_label.get(f"{side}{deg}"))
    else:
        for cand in ("左45", "右45", "左30", "右30"):
            add(by_label.get(cand))
    for path in faces:
        add(path)
    return order[:max_inputs]


def _description_text(desc: dict) -> str:
    return json.dumps(desc or {}, ensure_ascii=False, indent=2)


ANGLE_SENTENCES = {
    "正面": "正对镜头，标准正面照，五官完整对称",
    "左侧30": "头部向画面左侧旋转约 30°，轻微左侧脸，五官基本齐全",
    "左侧45": "头部向画面左侧旋转约 45°，呈现左侧 3/4 侧脸，仍能看清两只眼睛",
    "左侧60": "头部向画面左侧旋转约 60°，明显左侧脸，仍能看到另一侧眼睛的一部分",
    "左侧90": "头部向画面左侧旋转约 90°，呈现标准左侧脸，只看到一侧眼睛",
    "右侧30": "头部向画面右侧旋转约 30°，轻微右侧脸，五官基本齐全",
    "右侧45": "头部向画面右侧旋转约 45°，呈现右侧 3/4 侧脸，仍能看清两只眼睛",
    "右侧60": "头部向画面右侧旋转约 60°，明显右侧脸，仍能看到另一侧眼睛的一部分",
    "右侧90": "头部向画面右侧旋转约 90°，呈现标准右侧脸，只看到一侧眼睛",
}


def _as_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _angle_sentence_bucket(desc: dict | None) -> str:
    """档位模式：左侧/右侧 30/45/60/90，其余一律按正面。"""
    head = str((desc or {}).get("head_angle") or "").strip()
    if head in ANGLE_SENTENCES:
        return ANGLE_SENTENCES[head]
    norm = _normalize_angle(head)
    if norm and norm != "正面":
        side = "左侧" if norm.startswith("左") else "右侧"
        key = f"{side}{re.sub(r'[^0-9]', '', norm)}"
        if key in ANGLE_SENTENCES:
            return ANGLE_SENTENCES[key]
    return ANGLE_SENTENCES["正面"]


def angle_sentence(desc: dict | None, mode: str = "bucket") -> str:
    if str(mode or "").strip().lower() == "dynamic":
        return _angle_sentence_dynamic(desc)
    return _angle_sentence_bucket(desc)


def _angle_sentence_dynamic(desc: dict | None) -> str:
    """按模特图的实际 yaw/pitch/roll 组织角度句，不套固定档位。"""
    data = desc or {}
    head = str(data.get("head_angle") or "").strip()
    yaw = _as_float(data.get("yaw_degrees"))
    pitch = _as_float(data.get("pitch_degrees"))
    roll = _as_float(data.get("roll_degrees"))

    # 数值缺失时，用 head_angle 的档位兜底
    if abs(yaw) < 0.5:
        norm = _normalize_angle(head)
        if norm and norm != "正面":
            deg = _as_float(re.sub(r"\D", "", norm) or 0)
            yaw = -deg if norm.startswith("左") else deg
    if abs(pitch) < 0.5:
        if "低头" in head:
            pitch = -12
        elif "抬头" in head:
            pitch = 12

    if abs(yaw) < 5 and abs(pitch) < 5 and abs(roll) < 5:
        return "正对镜头，标准正面照，五官完整对称"

    parts: list[str] = []
    if abs(yaw) < 5:
        parts.append("头部基本正对镜头")
    else:
        side = "右" if yaw > 0 else "左"
        parts.append(f"头部向画面{side}侧旋转约 {abs(yaw):.0f}°")
    if abs(pitch) >= 5:
        parts.append(f"{'抬头' if pitch > 0 else '低头'}约 {abs(pitch):.0f}°")
    if abs(roll) >= 5:
        side = "右" if roll > 0 else "左"
        parts.append(f"头部向画面{side}侧倾斜约 {abs(roll):.0f}°")

    degree = abs(yaw)
    if degree < 10:
        parts.append("正面照，五官完整对称")
    elif degree < 40:
        parts.append("轻微侧脸，五官基本齐全")
    elif degree < 75:
        parts.append("3/4 侧脸，仍能看清两只眼睛")
    else:
        parts.append("标准侧脸，只看到一侧眼睛")
    return "，".join(parts)


def expression_sentence(desc: dict | None) -> str:
    """模特原表情是生成脸的主要依据，保留细节描述。"""
    data = desc or {}
    base = EXPRESSION_SENTENCES.get(str(data.get("expression") or "").strip(), "自然表情")
    detail = str(data.get("expression_detail") or "").strip()
    return f"{base}（{detail}）" if detail else base


def gaze_sentence(desc: dict | None) -> str:
    data = desc or {}
    base = GAZE_SENTENCES.get(str(data.get("gaze") or "").strip(), "视线自然")
    eyes = str(data.get("eyes") or "").strip()
    if eyes == "闭眼" and "闭合" not in base:
        base = "双眼自然闭合"
    elif eyes == "微闭" and "闭合" not in base:
        base = f"{base}，眼睛微闭"
    return base


def template_qc_desc(desc: dict | None) -> dict:
    """模板只固定棚拍光和干净遮挡；表情/视线仍按模特原图比对。"""
    data = dict(desc or {})
    data["lighting"] = "柔和均匀的正面光"
    data["lighting_detail"] = "浅灰色纯色摄影棚背景，柔和均匀的正面光"
    data["occlusion"] = "无"
    data["occlusion_detail"] = ""
    return data


def describe_face(
    conn, cfg: Config, task, stage: str = "pilot_face_describe",
) -> tuple[dict | None, api88.ApiResult]:
    prompt = read_prompt_file(cfg, "pilot/face_describe.md")
    text = f"[TASK:FACE_DESCRIBE]\n{prompt}"
    body = build_chat_body(cfg, cfg.llm_model, text, [task["model_path"]])
    result = api88.paid_chat(
        conn, cfg,
        task_id=task["id"], stage=stage, attempt=0,
        model=cfg.llm_model, body=body, expect="text",
    )
    if result.state != "succeeded":
        return None, result
    return api88.extract_json(result.text or ""), result


def generate_synthetic_face(
    conn, cfg: Config, task, desc: dict, input_faces: list[str],
    out_path: str | Path, attempt: int = 0,
    prompt_file: str = "pilot/face_generate.md",
    stage: str = "pilot_face_generate",
) -> tuple[Path | None, api88.ApiResult]:
    prompt = read_prompt_file(cfg, prompt_file)
    if prompt_file == ANGLE_PROMPT_FILE:
        text = (
            f"[TASK:FACE_GENERATE]\n"
            + prompt.replace(
                "{拍摄角度}",
                angle_sentence(desc, getattr(cfg, "face_angle_mode", "bucket")),
            )
            .replace("{表情}", expression_sentence(desc))
            .replace("{视线}", gaze_sentence(desc))
        )
    else:
        text = f"[TASK:FACE_GENERATE]\n{prompt}\n{_description_text(desc)}"
    body = build_chat_body(
        cfg, cfg.image_model, text, input_faces,
        image_resolution=cfg.image_resolution, aspect_ratio="3:4",
    )
    result = api88.paid_chat(
        conn, cfg,
        task_id=task["id"], stage=stage, attempt=attempt,
        model=cfg.image_model, body=body, expect="image",
    )
    if result.state != "succeeded" or not result.image:
        return None, result
    out = Path(out_path)
    atomic_write(out, result.image)
    return out, result


def qc_synthetic_face(
    conn, cfg: Config, task, synth_path: str | Path,
    reference_faces: list[str], desc: dict, attempt: int = 0,
    stage: str = "pilot_face_generate_qc", template: bool = False,
) -> tuple[dict | None, api88.ApiResult]:
    prompt = read_prompt_file(cfg, "pilot/face_qc.md")
    expected = template_qc_desc(desc) if template else desc
    text = f"[TASK:FACE_GENERATE_QC]\n{prompt}\n{_description_text(expected)}"
    body = build_chat_body(
        cfg, cfg.llm_model, text, [str(synth_path), *reference_faces],
    )
    result = api88.paid_chat(
        conn, cfg,
        task_id=task["id"], stage=stage, attempt=attempt,
        model=cfg.llm_model, body=body, expect="text",
    )
    if result.state != "succeeded":
        return None, result
    return api88.extract_json(result.text or ""), result


def swap_face_onto_model(
    conn, cfg: Config, task, synth_path: str | Path,
    out_path: str | Path, attempt: int = 0,
) -> tuple[Path | None, api88.ApiResult]:
    prompt = read_prompt_file(cfg, "pilot/face_swap.md")
    text = f"[TASK:FACE_SWAP]\n{prompt}"
    body = build_chat_body(
        cfg, cfg.image_model, text, [task["model_path"], str(synth_path)],
        image_resolution=cfg.image_resolution,
        aspect_ratio=best_aspect_ratio(task["model_path"]),
    )
    result = api88.paid_chat(
        conn, cfg,
        task_id=task["id"], stage="pilot_face_swap", attempt=attempt,
        model=cfg.image_model, body=body, expect="image",
    )
    if result.state != "succeeded" or not result.image:
        return None, result
    out = Path(out_path)
    atomic_write(out, result.image)
    return out, result


def qc_swapped_base(
    conn, cfg: Config, task, swapped_path: str | Path,
    synth_path: str | Path, attempt: int = 0,
    stage: str = "pilot_face_swap_qc",
) -> tuple[dict | None, api88.ApiResult]:
    prompt = read_prompt_file(cfg, "pilot/face_swap_qc.md")
    text = f"[TASK:FACE_SWAP_QC]\n{prompt}"
    body = build_chat_body(
        cfg, cfg.llm_model, text,
        [task["model_path"], str(swapped_path), str(synth_path)],
    )
    result = api88.paid_chat(
        conn, cfg,
        task_id=task["id"], stage=stage, attempt=attempt,
        model=cfg.llm_model, body=body, expect="text",
    )
    if result.state != "succeeded":
        return None, result
    return api88.extract_json(result.text or ""), result


def build_variant_plan(
    base_plan: list[dict], face_path: str, view: str = "",
    base_path: str | None = None, synthetic: bool = True,
    face_first: bool = False, base_label: str = "",
) -> list[dict]:
    """复制现有 plan，替换人脸；face_first 时图1=人脸、图2=底图。"""
    try:
        plan = json.loads(json.dumps(base_plan, ensure_ascii=False))
    except (TypeError, ValueError):
        return []
    if len(plan) < 2 or plan[0].get("kind") != "model" or plan[1].get("kind") != "face":
        return []
    plan[1]["path"] = str(face_path)
    face_kind = "合成" if synthetic else "真实照片"
    plan[1]["label"] = f"目标人脸（{face_kind}；{view or '对应角度'}；身份基准）"
    if base_path:
        plan[0]["path"] = str(base_path)
        plan[0]["label"] = base_label or "底图（已完成换脸；脸必须保持不变；背景风格参考）"
    if face_first:
        plan[0], plan[1] = plan[1], plan[0]
        plan[0]["label"] = f"目标人脸（{face_kind}；{view or '对应角度'}；身份基准，最高优先级）"
        plan[1]["label"] = base_label or "底图 + 背景风格参考（姿势、衣服、背景描述参考、构图基准）"
        for idx, item in enumerate(plan, start=1):
            item["index"] = idx
    return plan


def build_defer_b_plan(
    base_plan: list[dict], face_path: str, view: str, model_path: str,
    *, synthetic: bool = False, face_first: bool = True, max_refs: int = 6,
) -> list[dict]:
    """defer 模式的 B 计划：图1=脸，图2=模特原图，图3+ 服装；face_first 截到 6 张。"""
    plan = build_variant_plan(
        base_plan, face_path, view, base_path=model_path,
        synthetic=synthetic, face_first=face_first,
        base_label="模特原图（姿势/衣服/背景风格参考基准）",
    )
    if face_first:
        plan = plan[:max_refs]
    return plan


def run_variant_generate(
    conn, cfg: Config, task, prompt: str, plan: list[dict],
    out_path: str | Path, stage: str, attempt: int = 0,
    preserve_face: bool = False, aspect_path: str | None = None,
    background_description: str = "",
) -> tuple[Path | None, api88.ApiResult]:
    if not prompt or not plan:
        return None, api88.ApiResult(state="failed_known", error="缺少提示词或参考图计划")
    from .oneshot import ensure_background_generation_prompt
    prompt = ensure_background_generation_prompt(
        prompt, plan, description=background_description
    )
    if preserve_face:
        prompt = (
            f"{prompt}\n\n注意：底图里的人物已经是目标人脸；换衣服时保持底图的脸、"
            "五官、脸型、肤色、发型、头部角度不变，只替换服装。"
        )
    paths = [str(item.get("path") or "") for item in plan]
    if any(not p for p in paths):
        return None, api88.ApiResult(state="failed_known", error="参考图计划含空路径")
    body = build_chat_body(
        cfg, cfg.image_model, prompt, paths,
        image_resolution=cfg.image_resolution,
        aspect_ratio=best_aspect_ratio(aspect_path or paths[0]),
    )
    result = api88.paid_chat(
        conn, cfg,
        task_id=task["id"], stage=stage, attempt=attempt,
        model=cfg.image_model, body=body, expect="image",
    )
    if result.state != "succeeded" or not result.image:
        return None, result
    out = Path(out_path)
    atomic_write(out, result.image)
    return out, result


def run_pilot_qc(
    conn, cfg: Config, task, final_path: str | Path, variant: str,
) -> tuple[dict | None, api88.ApiResult]:
    """用正式 8 项 QC 提示词质检试点成品；不写任务表。"""
    fake = dict(task)
    fake["final_path"] = str(final_path)
    text, paths = build_qc_text(cfg, fake)
    body = build_chat_body(cfg, cfg.llm_model, text, paths)
    result = api88.paid_chat(
        conn, cfg,
        task_id=task["id"], stage=f"pilot_qc_{variant}", attempt=0,
        model=cfg.llm_model, body=body, expect="text",
    )
    if result.state != "succeeded":
        return None, result
    qc = parse_qc_json(result.text or "")
    if qc is None:
        return None, result
    qc = apply_hard_checks(qc, str(final_path), task["model_path"])
    qc["overall"] = aggregate(qc)
    qc["_overall"] = qc["overall"]
    return qc, result


REGRESSION_ITEMS = {
    "garment_details", "garment_shape", "outfit_match",
    "background", "wearing_logic", "lighting",
}


def synth_face_ok(qc: dict | None) -> bool:
    """第二轮更严格的合成脸门槛：身份 gate + 分数 + 无关键问题。"""
    if not qc:
        return False
    if qc.get("identity_gate") != "pass" or qc.get("overall") != "pass":
        return False
    if qc.get("critical_issues"):
        return False
    if qc.get("identity_confidence") == "low":
        return False
    score = qc.get("identity_score")
    try:
        score_value = int(score)
    except (TypeError, ValueError):
        score_value = None
    if score_value is not None and score_value < 7:
        return False
    features = qc.get("feature_check") or {}
    if any(str(v).lower() == "different" for v in features.values()):
        return False
    return True


def clean_pass(qc: dict | None) -> bool:
    """按用户标准：脸通过，整体 QC 通过，且衣服/背景等非姿势项没有回退。"""
    if not face_passed(qc):
        return False
    overall = qc.get("overall") or qc.get("_overall")
    if overall is None:
        overall = aggregate(qc, list((qc.get("items") or {}).keys()))
    if overall != "pass":
        return False
    return not (set(failed_items(qc)) & REGRESSION_ITEMS)


def failed_items(qc: dict | None) -> list[str]:
    if not qc:
        return []
    return [
        key for key, value in (qc.get("items") or {}).items()
        if value.get("verdict") == "fail"
    ]


def face_passed(qc: dict | None) -> bool:
    if not qc:
        return False
    return (qc.get("items", {}).get("face_identity", {}).get("verdict") == "pass")
