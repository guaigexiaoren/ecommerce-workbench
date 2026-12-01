"""一次生成的参考图计划与中文提示词拼装。"""
from __future__ import annotations

import json
from pathlib import Path

from .roles import BOTTOM, DETAIL_PRIORITY, SET, TOP


def _json(value, default):
    if not value:
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def task_roles(task) -> list[dict]:
    return _json(task["clothing_roles"], [])


def task_faces(task) -> list[str]:
    paths = _json(task["face_paths"], [])
    if not paths and task["face_path"]:
        paths = [task["face_path"]]
    return paths


def front_face(faces: list[str]) -> str:
    """优先取文件名带「正面」的人脸，找不到就用第一张。"""
    for path in faces:
        name = Path(path).name.lower()
        if "正面" in name or "front" in name:
            return path
    return faces[0] if faces else ""


def role_label(item: dict) -> str:
    part = item.get("part") or ""
    role = item.get("role") or ""
    if item.get("group") == "整体":
        if role in ("正面", "背面") and part:
            return f"{part}{role}整体图"
        return f"{part}整体图" if part else "整体图"
    if part:
        return f"{part}{role}细节图"
    return f"{role}细节图"


def build_reference_plan(cfg, task, generation_face: str | None = None,
                         face_view: str | None = None) -> list[dict]:
    """参考图顺序：底图 → 目标人脸 → 服装整体 → 细节。

    生成只带 1 张与模特头部角度最接近的人脸；4 张以上人脸容易让模型
    把人物转成正面、改姿势。其余人脸留给质检比对。
    """
    roles = task_roles(task)
    faces = task_faces(task)
    if not roles or not faces:
        return []
    gen_face = generation_face if generation_face in faces else front_face(faces)
    budget = cfg.max_one_shot_refs - 2  # 留 1 张底图 + 1 张人脸
    if budget < 1:
        return []

    overall: dict[str, list[dict]] = {}
    details: dict[str, list[dict]] = {}
    for role in roles:
        part = role.get("part") or task["task_type"] or ""
        if role.get("group") == "整体":
            overall.setdefault(part, []).append(role)
        else:
            details.setdefault(part, []).append(role)

    parts = [TOP, BOTTOM]
    if not any(overall.get(p) or details.get(p) for p in parts):
        parts = [""]

    ordered: list[dict] = []
    for part in parts:
        items = overall.get(part, [])
        items = sorted(items, key=lambda x: (0 if x.get("role") == "正面" else 1, x.get("path", "")))
        ordered.extend(items[:2])
    if len(ordered) > budget:
        ordered = sorted(ordered, key=lambda x: (0 if x.get("role") == "正面" else 1, x.get("part") != TOP))
        ordered = ordered[:budget]

    remaining = budget - len(ordered)
    detail_items: list[dict] = []
    if remaining > 0:
        buckets = []
        for part in parts:
            buckets.extend(details.get(part, []))
        buckets.sort(
            key=lambda x: (
                DETAIL_PRIORITY.get(x.get("role"), 99),
                0 if x.get("part") == TOP else 1,
                x.get("path", ""),
            )
        )
        detail_items = buckets[:remaining]

    plan: list[dict] = [
        {
            "path": Path(task["model_path"]).as_posix(), "kind": "model",
            "part": "", "role": "",
            "label": "底图（姿势、构图、背景、下装、鞋、包、手持物品基准）",
        },
        {
            "path": gen_face, "kind": "face", "part": "", "role": "",
            "label": f"目标人脸（{face_view or '正面'}；身份基准）",
        },
    ]
    for item in ordered:
        plan.append({
            "path": item["path"], "kind": "overall",
            "part": item.get("part", ""), "role": item.get("role", ""),
            "label": role_label(item),
        })
    for item in detail_items:
        plan.append({
            "path": item["path"], "kind": "detail",
            "part": item.get("part", ""), "role": item.get("role", ""),
            "label": role_label(item),
        })
    for idx, item in enumerate(plan, start=1):
        item["index"] = idx
    # 硬约束：图1 是底图，图2 是本次生成的人脸
    if plan[0]["kind"] != "model" or plan[1]["kind"] != "face" or plan[1]["path"] != gen_face:
        return []
    return plan


def _kw_line(keyword: dict | None) -> str:
    if not isinstance(keyword, dict):
        return ""
    parts = []
    for key in ("category", "colors", "fabric", "fit", "collar", "sleeves", "length",
                "waistline", "hem", "closures", "pockets", "pattern", "trims"):
        value = keyword.get(key)
        if isinstance(value, list):
            value = "、".join(str(v) for v in value if v)
        if value:
            parts.append(str(value))
    return "，".join(parts)


def _length_line(hint: dict | None) -> str:
    if not isinstance(hint, dict):
        return ""
    parts = []
    for key in ("length", "waistline", "hem"):
        value = hint.get(key)
        if value:
            parts.append(str(value))
    return "；".join(parts)


def build_one_shot_prompt(task, plan: list[dict], analysis: dict,
                          face_view: str | None = None) -> str:
    if len(plan) < 2:
        return ""
    task_type = task["task_type"] or ""
    face_label = face_view or "正面"

    if task_type == TOP:
        task_line = (
            "将[图1]中人物的上装改为图3 及之后的服装参考图中的上装；"
            "下装、鞋、包、配饰、手持物品全部保留图1原样。"
        )
        keep_line = "图1 原来的上装不再出现；下装、鞋、包、配饰、手持物品保持不变。"
    elif task_type == BOTTOM:
        task_line = (
            "将[图1]中人物的下装改为图3 及之后的服装参考图中的下装；"
            "上装、鞋、包、配饰、手持物品全部保留图1原样。"
        )
        keep_line = "图1 原来的下装不再出现；上装、鞋、包、配饰、手持物品保持不变。"
    else:
        task_line = (
            "将[图1]中人物的上装和下装一起改为图3 及之后的服装参考图中的对应服装；"
            "鞋、包、配饰、手持物品保留图1原样。"
        )
        keep_line = "图1 原来的上装和下装都不再出现；鞋、包、配饰、手持物品保持不变。"

    table = "\n".join(f"图{x['index']} = {x['label']}" for x in plan)
    top_kw = _kw_line((analysis.get("garment_keywords") or {}).get("top"))
    bottom_kw = _kw_line((analysis.get("garment_keywords") or {}).get("bottom"))
    top_len = _length_line((analysis.get("length_hint") or {}).get("top"))
    bottom_len = _length_line((analysis.get("length_hint") or {}).get("bottom"))

    return f"""# 任务
{task_line}
把图2 的人脸身份换到图1 人物脸上，只输出一张写实电商全身照，不要拼图或多张。

# 参考图编号
{table}

# 身份/姿势（最高优先级）
- 输出人物的五官、脸型、眉形、眼睛、鼻子、嘴唇、肤色必须来自图2，不是图1 原模特。
- 图2 是{face_label}角度；如果图1 原模特戴眼镜而图2 不戴，输出必须去掉眼镜；图2 戴眼镜则保留。
- 如果图1 有帽子、头发、口罩等遮挡，保留遮挡物，但露出的鼻子、嘴唇、下颌、肤色必须与图2 一致；不得保留图1 原模特的侧脸或正脸轮廓。
- 只替换头部五官和服装；图1 的发型轮廓、发际线、头部角度、身体、四肢、手部动作、手持物品、姿势、背景必须保持不变。
- 不得让图1 人物转身正对镜头、站定或重新摆姿势；人物与景物比例协调自然。

# 服装关键词（必须逐项还原）
上装：{top_kw or "以上装整体图为准"}
下装：{bottom_kw or "以下装整体图为准"}

# 长度/版型（必须遵守）
上装：{top_len or "以上装整体图比例为准，不自行改短/加长"}
下装：{bottom_len or "以下装整体图比例为准，不自行改短/加长"}

# 要求
1. 服装穿着合身自然；{keep_line}
2. 保持服装的面料质感、颜色、文字、图案、纹理、设计细节、人物、背景不变；绗缝/格纹/拼接线的方向和位置必须与参考图一致，禁止新增竖向绗缝或方格纹；不要出现水印。
3. 姿势、场景、光线、角度、构图、裁切参考图1。
4. 上装与下装同时替换时，层次必须正确：上装下摆覆盖/塞入下装、腰线位置以整体图为准；不得把两件衣服合并、错位、串色、串款。
5. 表情力度可参考图1，但脸必须是图2 的人；不美颜、不改年龄性别、不改姿势和背景。
6. 超写实手持拍摄，85mm f/1.8，皮肤毛孔/小痣/肤色变化，眼睛多层捕光，单根头发，唇纹，胶片颗粒，面部高清晰对焦。
7. 禁止文字、水印、边框、拼图；禁止多手多腿、重复衣物、悬浮布料；禁止新增包、帽子、首饰、腰带。
"""
