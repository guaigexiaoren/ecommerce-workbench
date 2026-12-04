"""一次生成的参考图计划与中文提示词拼装。"""
from __future__ import annotations

import json
from pathlib import Path

from .roles import BOTTOM, SET, TOP, WHOLE_EFFECT_DIR, balance_details, overall_rank

FRAMING_FULL = "full_body"
FRAMING_THREE_QUARTER = "three_quarter"
FRAMING_UPPER = "upper_body"
FRAMING_LOWER = "lower_body"
FRAMING_UNKNOWN = "unknown"
FRAMING_VALUES = (
    FRAMING_FULL, FRAMING_THREE_QUARTER, FRAMING_UPPER, FRAMING_LOWER, FRAMING_UNKNOWN,
)
_FRAMING_ALIASES = {
    "全身": FRAMING_FULL, "全身照": FRAMING_FULL, "full": FRAMING_FULL, "fullbody": FRAMING_FULL,
    "七分": FRAMING_THREE_QUARTER, "过膝": FRAMING_THREE_QUARTER,
    "七分/过膝": FRAMING_THREE_QUARTER, "threequarter": FRAMING_THREE_QUARTER,
    "上半身": FRAMING_UPPER, "半身": FRAMING_UPPER, "upper": FRAMING_UPPER,
    "upperbody": FRAMING_UPPER,
    "下装局部": FRAMING_LOWER, "下半身": FRAMING_LOWER, "只有下装": FRAMING_LOWER,
    "lower": FRAMING_LOWER, "lowerbody": FRAMING_LOWER,
    "未知": FRAMING_UNKNOWN, "未判定": FRAMING_UNKNOWN,
}
_FRAMING_LABELS = {
    FRAMING_FULL: "全身",
    FRAMING_THREE_QUARTER: "七分/过膝",
    FRAMING_UPPER: "上半身",
    FRAMING_LOWER: "下装局部",
    FRAMING_UNKNOWN: "未判定",
}
_FRAMING_RULES = {
    FRAMING_FULL: "图1 是全身构图：保持头顶到脚/鞋的现有取景和人物比例，不要额外拉远，也不要裁掉脚。",
    FRAMING_THREE_QUARTER: "图1 是七分/过膝构图：保持图1 现有的下边界（膝、小腿或大腿）；脚、鞋未入画时不得补画，不得拉远成全身。",
    FRAMING_UPPER: "图1 是上半身构图：只输出图1 可见的上半身范围（通常是头部到腰/臀）；图1 没拍到的头部、腰以下、腿、脚、鞋都不得补画。",
    FRAMING_LOWER: "图1 是下装局部构图：只输出图1 可见的腰部/下装/腿部范围；严禁补头、补脸、补上身、补手臂/手、补脚/鞋；严禁拉远成半身或全身。",
    FRAMING_UNKNOWN: "构图类型未判定：以图1 实际像素边界为准，宁可让服装被画框裁切，也不新增任何图1 不可见的身体部位或扩大画布。",
}


def normalize_framing(value) -> str:
    """把选脸模型返回的构图类型规范成固定枚举。"""
    raw = str(value or "").strip().lower()
    if raw in FRAMING_VALUES:
        return raw
    return _FRAMING_ALIASES.get(raw, FRAMING_UNKNOWN)


def framing_label(value) -> str:
    return _FRAMING_LABELS[normalize_framing(value)]


def visible_parts(framing) -> set[str]:
    """该构图下实际可见、可以替换的服装部位。"""
    value = normalize_framing(framing)
    if value == FRAMING_LOWER:
        return {BOTTOM}
    if value == FRAMING_UPPER:
        return {TOP}
    return {TOP, BOTTOM}


def framing_block(framing, note: str = "") -> str:
    value = normalize_framing(framing)
    lines = [
        "# 构图/裁切（最高优先级）",
        "- 图1 是唯一的构图基准：保持图1 的机位、焦距、人物位置、画布边界和可见身体范围不变。",
        "- 图1 中不可见的身体部位，成品也不得出现；图1 在哪里裁掉，成品就在哪里裁掉。",
        "- 禁止为了展示完整衣长、裤长、袖长或鞋而缩小人物、拉远镜头、扩展画布，或补画头、脸、上身、手臂、腿、脚。",
        "- 服装可以被画框自然裁切；被图1 裁掉的服装部分不要补画。",
        f"- 构图分类：{framing_label(value)}。" + (f" {note}" if note else ""),
        f"- {_FRAMING_RULES[value]}",
    ]
    return "\n".join(lines)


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
    if item.get("group") == WHOLE_EFFECT_DIR:
        return f"{part}上身效果参考图" if part else "上身效果参考图"
    if item.get("group") == "整体":
        if role in ("正面", "背面") and part:
            return f"{part}{role}白底图"
        return f"{part}白底图" if part else "白底图"
    if part:
        return f"{part}{role}细节图"
    return f"{role}细节图"


def build_reference_plan(cfg, task, generation_face: str | None = None,
                         face_view: str | None = None,
                         skip_face: bool = False,
                         model_framing: str | None = None,
                         model_framing_note: str = "") -> list[dict]:
    """参考图顺序：底图 → 目标人脸 → 服装白底图 → 上身效果 → 细节。

    生成只带 1 张与模特头部角度最接近的人脸；4 张以上人脸容易让模型
    把人物转成正面、改姿势。其余人脸留给质检比对。
    无脸模式（skip_face=True）不带人脸，只带底图和服装参考。
    """
    roles = task_roles(task)
    faces = task_faces(task)
    framing = normalize_framing(model_framing)
    visible = visible_parts(framing)
    if not roles:
        return []
    if not skip_face and not faces:
        return []
    gen_face = ""
    if not skip_face:
        gen_face = generation_face if generation_face in faces else front_face(faces)
    budget = cfg.max_one_shot_refs - (1 if skip_face else 2)  # 留底图（及人脸）
    if budget < 1:
        return []

    overall: dict[str, list[dict]] = {}
    worn: list[dict] = []
    details: dict[str, list[dict]] = {}
    for role in roles:
        part = role.get("part") or task["task_type"] or ""
        group = role.get("group")
        if group == "整体":
            overall.setdefault(part, []).append(role)
        elif group == WHOLE_EFFECT_DIR:
            worn.append(role)
        elif group == "细节":
            details.setdefault(part, []).append(role)

    parts = [p for p in (TOP, BOTTOM) if p in visible]
    if not any(overall.get(p) or details.get(p) for p in parts):
        # 兼容没有拆上装/下装的旧套装结构
        if not any((r.get("part") or "") in (TOP, BOTTOM) for r in roles):
            parts = [""]

    ordered: list[dict] = []
    top_extra: list[dict] = []
    for part in parts:
        items = overall.get(part, [])
        items = sorted(items, key=lambda x: (overall_rank(x.get("role")), x.get("path", "")))
        ordered.extend(items[:2])
        if len(items) > 2:
            top_extra.extend(items[2:4])
    if len(ordered) > budget:
        ordered = sorted(ordered, key=lambda x: (overall_rank(x.get("role")), x.get("part") != TOP))
        ordered = ordered[:budget]

    # 上身效果最多带 2 张进生成；上半身/下装局部构图不带，避免诱导补全身
    include_worn = framing not in (FRAMING_UPPER, FRAMING_LOWER)
    extra_overall = balance_details(worn, 2, parts) if include_worn else []
    if len(extra_overall) < 2:
        extra_overall.extend(top_extra[: 2 - len(extra_overall)])
    extra_overall = extra_overall[:max(0, min(2, budget - len(ordered)))]
    remaining = budget - len(ordered) - len(extra_overall)
    detail_items: list[dict] = []
    if remaining > 0:
        buckets = []
        for part in parts:
            buckets.extend(details.get(part, []))
        detail_items = balance_details(buckets, remaining, parts)

    if not ordered and not extra_overall and not detail_items:
        return []

    plan: list[dict] = [
        {
            "path": Path(task["model_path"]).as_posix(), "kind": "model",
            "part": "", "role": "",
            "model_framing": framing,
            "model_framing_note": model_framing_note,
            "label": (
                "底图（姿势、构图、裁切、背景、光线基准；"
                f"构图类型：{framing_label(framing)}；"
                "成品必须保持同样的可见身体范围，图1 没有的部位不得补画）"
            ),
        },
    ]
    if not skip_face:
        plan.append({
            "path": gen_face, "kind": "face", "part": "", "role": "",
            "label": f"目标人脸（{face_view or '正面'}；身份基准）",
        })
    for item in ordered:
        plan.append({
            "path": item["path"], "kind": "overall",
            "part": item.get("part", ""), "role": item.get("role", ""),
            "label": role_label(item),
        })
    for item in extra_overall:
        part = item.get("part") or ""
        plan.append({
            "path": item["path"], "kind": "overall_extra",
            "part": part, "role": item.get("role", ""),
            "label": (
                f"{part}补充参考图（上身效果：只参考服装本体的面料、版型、细节；不参考人物、全身构图和身体范围）"
                if part else
                "补充参考图（上身效果：只参考服装本体的面料、版型、细节；不参考人物、全身构图和身体范围）"
            ),
        })
    for item in detail_items:
        plan.append({
            "path": item["path"], "kind": "detail",
            "part": item.get("part", ""), "role": item.get("role", ""),
            "label": role_label(item),
        })
    for idx, item in enumerate(plan, start=1):
        item["index"] = idx
    # 硬约束：图1 是底图；需要换脸时图2 必须是选定人脸
    if plan[0]["kind"] != "model":
        return []
    if skip_face:
        if any(x["kind"] == "face" for x in plan):
            return []
    elif len(plan) < 2 or plan[1]["kind"] != "face" or plan[1]["path"] != gen_face:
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
                          face_view: str | None = None,
                          skip_face: bool = False) -> str:
    if len(plan) < 2:
        return ""
    task_type = task["task_type"] or ""
    face_label = face_view or "正面"
    framing = normalize_framing(plan[0].get("model_framing") if plan else "")
    framing_note = str(plan[0].get("model_framing_note") or "")
    visible = visible_parts(framing)
    show_top = TOP in visible
    show_bottom = BOTTOM in visible

    if task_type == TOP:
        if show_top:
            task_line = (
                "将[图1]中人物的上装改为图3 及之后的服装参考图中的上装；"
                "下装、鞋、包、配饰、手持物品全部保留图1原样。"
            )
            keep_line = "图1 原来的上装不再出现；下装、鞋、包、配饰、手持物品保持不变。"
        else:
            task_line = "图1 未展示上装区域：保持图1 原样，不得补画上装或改变构图。"
            keep_line = "保持图1 原样；不得补画上装。"
    elif task_type == BOTTOM:
        if show_bottom:
            task_line = (
                "将[图1]中人物的下装改为图3 及之后的服装参考图中的下装；"
                "上装、鞋、包、配饰、手持物品全部保留图1原样。"
            )
            keep_line = "图1 原来的下装不再出现；上装、鞋、包、配饰、手持物品保持不变。"
        else:
            task_line = "图1 未展示下装区域：保持图1 原样，不得补画下装或改变构图。"
            keep_line = "保持图1 原样；不得补画下装。"
    else:
        if show_top and show_bottom:
            task_line = (
                "将[图1]中人物的上装和下装一起改为图3 及之后的服装参考图中的对应服装；"
                "鞋、包、配饰、手持物品保留图1原样。"
            )
            keep_line = "图1 原来的上装和下装都不再出现；鞋、包、配饰、手持物品保持不变。"
        elif show_bottom:
            task_line = (
                "只将[图1]中可见的下装改为图3 及之后的服装参考图中的下装；"
                "上装不在图1可见范围，严禁补画上装；鞋、包、配饰、手持物品若可见则保留图1原样。"
            )
            keep_line = "图1 原来的下装不再出现；图1 未展示的上装保持不可见，不得补画；可见的鞋、包、配饰、手持物品保持不变。"
        elif show_top:
            task_line = (
                "只将[图1]中可见的上装改为图3 及之后的服装参考图中的上装；"
                "下装不在图1可见范围，严禁补画下装、腿或脚；鞋、包、配饰、手持物品若可见则保留图1原样。"
            )
            keep_line = "图1 原来的上装不再出现；图1 未展示的下装保持不可见，不得补画腿或脚；可见的鞋、包、配饰、手持物品保持不变。"
        else:
            task_line = "图1 未展示可替换的服装区域：保持图1 原样，不得改变构图或补画任何身体部位。"
            keep_line = "保持图1 原样。"

    table = "\n".join(f"图{x['index']} = {x['label']}" for x in plan)
    top_kw = _kw_line((analysis.get("garment_keywords") or {}).get("top"))
    bottom_kw = _kw_line((analysis.get("garment_keywords") or {}).get("bottom"))
    top_len = _length_line((analysis.get("length_hint") or {}).get("top"))
    bottom_len = _length_line((analysis.get("length_hint") or {}).get("bottom"))
    if task_type == TOP:
        top_kw_text = (top_kw or "以上装白底图为准") if show_top else "图1 未展示上装区域，不得生成或补画；上装参考图仅用于核对。"
        bottom_kw_text = "保持图1原样，不替换" if show_bottom else "图1 未展示下装区域，不得生成或补画。"
        top_len_text = (top_len or "以上装白底图比例为准，不自行改短/加长") if show_top else "图1 未展示上装区域；不得为了展示衣长而改变构图或补画上装。"
        bottom_len_text = "保持图1原样"
    elif task_type == BOTTOM:
        top_kw_text = "保持图1原样，不替换" if show_top else "图1 未展示上装区域，不得生成或补画。"
        bottom_kw_text = (bottom_kw or "以下装白底图为准") if show_bottom else "图1 未展示下装区域，不得生成或补画；下装参考图仅用于核对。"
        top_len_text = "保持图1原样"
        bottom_len_text = (bottom_len or "以下装白底图比例为准，不自行改短/加长") if show_bottom else "图1 未展示下装区域；不得为了展示裤长而改变构图或补画下装。"
    else:
        top_kw_text = (top_kw or "以上装白底图为准") if show_top else "图1 未展示上装区域，不得生成或补画；上装参考图仅用于核对。"
        bottom_kw_text = (bottom_kw or "以下装白底图为准") if show_bottom else "图1 未展示下装区域，不得生成或补画；下装参考图仅用于核对。"
        top_len_text = (top_len or "以上装白底图比例为准，不自行改短/加长") if show_top else "图1 未展示上装区域；不得为了展示衣长而改变构图或补画上装。"
        bottom_len_text = (bottom_len or "以下装白底图比例为准，不自行改短/加长") if show_bottom else "图1 未展示下装区域；不得为了展示裤长而改变构图或补画下装。"
    extra_refs = [f"图{x['index']}" for x in plan if x.get("kind") == "overall_extra"]
    if extra_refs:
        texture_line = (
            f"面料质感优先参考{'、'.join(extra_refs)}（上身效果/补充参考图）：保持自然平整，"
            "保留参考图可见的材质纹理与缝线（如绗缝、条纹、格纹），方向和间距一致；禁止夸张褶皱、起球、破损。"
        )
    else:
        texture_line = (
            "面料质感以白底图和细节图为准：保持自然平整，保留参考图可见的材质纹理与缝线（如绗缝、条纹、格纹），"
            "方向和间距一致；禁止夸张褶皱、起球、破损。"
        )

    if skip_face:
        if task_type == TOP:
            if show_top:
                no_face_task = (
                    "将[图1]中人物的上装改为图2 及之后的服装参考图中的上装；"
                    "下装、鞋、包、配饰、手持物品全部保留图1原样。"
                )
                no_face_keep = "图1 原来的上装不再出现；下装、鞋、包、配饰、手持物品保持不变。"
                no_face_label = "上装"
            else:
                no_face_task = "图1 未展示上装区域：保持图1 原样，不得补画上装或改变构图。"
                no_face_keep = "保持图1 原样；不得补画上装。"
                no_face_label = "可见区域"
        elif task_type == BOTTOM:
            if show_bottom:
                no_face_task = (
                    "将[图1]中人物的下装改为图2 及之后的服装参考图中的下装；"
                    "上装、鞋、包、配饰、手持物品全部保留图1原样。"
                )
                no_face_keep = "图1 原来的下装不再出现；上装、鞋、包、配饰、手持物品保持不变。"
                no_face_label = "下装"
            else:
                no_face_task = "图1 未展示下装区域：保持图1 原样，不得补画下装或改变构图。"
                no_face_keep = "保持图1 原样；不得补画下装。"
                no_face_label = "可见区域"
        else:
            if show_top and show_bottom:
                no_face_task = (
                    "将[图1]中人物的上装和下装一起改为图2 及之后的服装参考图中的对应服装；"
                    "鞋、包、配饰、手持物品保留图1原样。"
                )
                no_face_keep = "图1 原来的上装和下装都不再出现；鞋、包、配饰、手持物品保持不变。"
                no_face_label = "上装和下装"
            elif show_bottom:
                no_face_task = (
                    "只将[图1]中可见的下装改为图2 及之后的服装参考图中的下装；"
                    "上装不在图1可见范围，严禁补画上装；鞋、包、配饰、手持物品若可见则保留图1原样。"
                )
                no_face_keep = "图1 原来的下装不再出现；图1 未展示的上装保持不可见，不得补画；可见的鞋、包、配饰、手持物品保持不变。"
                no_face_label = "下装"
            elif show_top:
                no_face_task = (
                    "只将[图1]中可见的上装改为图2 及之后的服装参考图中的上装；"
                    "下装不在图1可见范围，严禁补画下装、腿或脚；鞋、包、配饰、手持物品若可见则保留图1原样。"
                )
                no_face_keep = "图1 原来的上装不再出现；图1 未展示的下装保持不可见，不得补画腿或脚；可见的鞋、包、配饰、手持物品保持不变。"
                no_face_label = "上装"
            else:
                no_face_task = "图1 未展示可替换的服装区域：保持图1 原样，不得改变构图或补画任何身体部位。"
                no_face_keep = "保持图1 原样。"
                no_face_label = "可见区域"
        no_top_kw = top_kw_text
        no_bottom_kw = bottom_kw_text
        no_top_len = top_len_text
        no_bottom_len = bottom_len_text

        return f"""# 任务
{no_face_task}
只输出一张写实电商服装图，严格保持图1 原有构图、裁切、机位和可见身体范围，不要拼图或多张。

# 参考图编号
{table}

{framing_block(framing, framing_note)}

# 姿势/背景（最高优先级）
- 保持图1的姿势、身材比例、机位、构图、背景、光线不变。
- 本次不需要换脸：图1 原来的人物、脸、发型、表情保持原样；如果脸被遮挡、背对镜头或不在画面内，保持原样，不要补画、替换或生成新脸。图1 没出现的头、脸、上身、腿、脚也保持不出现。
- 只替换{no_face_label}；其余衣物、鞋、包、配饰、手持物品保持不变。
- 只对服装区域做局部替换：图1 的人物姿势、身体轮廓、四肢、手、腿、脚、头部位置、构图、裁切必须逐项保持；不得重绘或改变人体结构。

# 服装关键词（必须逐项还原）
上装：{no_top_kw}
下装：{no_bottom_kw}

# 长度/版型（只约束服装本体，不得改变构图）
- 以下信息只用于核对服装本体的版型比例；图1 看不到对应部位时，不得为了展示衣长/裤长而拉远镜头、扩展画布或补画身体。
上装：{no_top_len}
下装：{no_bottom_len}

# 面料质感（必须遵守）
{texture_line}

# 参考图使用边界
- 图2 及之后的参考图中，若某张是真人上身效果图（图中有人穿着这件衣服），只用于核对衣长、裤长、腰线、下摆位置、版型比例和面料质感；不要参考其中人物的脸、发型、肤色、身材、背景和姿势，服装本体以平铺白底图和细节图为准。
- 这些信息只用于服装本体，不得据此改变图1 的构图/裁切，不得把参考图中的完整人体、全身比例或画外身体部位带入成品。

# 要求
1. 服装穿着合身自然；{no_face_keep}
2. 服装的版型、颜色、面料、图案、纽扣、拉链、口袋、纹理必须与参考图一致；不得改成其他款式；图1 原服装的领口、袖口、下摆、腰头、纽扣、拉链、口袋、松紧带、纹理必须彻底移除，不得残留；新服装完全以参考图为准；不要出现水印。
3. 姿势、场景、光线、角度、构图、裁切必须与图1 一致；图1 没有的身体部位不得补画。
4. 不得新增包、帽子、首饰、腰带；禁止多手多腿、重复衣物、悬浮布料。
5. 当上装和下装在图1 中都可见时，层次必须正确：上装下摆覆盖/塞入下装、腰线位置以白底图为准；不得把两件衣服合并、错位、串色、串款。
6. 超写实电商摄影，85mm f/1.8，自然光影，高清材质细节；禁止文字、水印、边框、拼图。
"""

    return f"""# 任务
{task_line}
把图2 的人脸身份换到图1 人物脸上，只输出一张与图1 相同构图和裁切的写实电商服装图，不要拼图或多张。

# 参考图编号
{table}

{framing_block(framing, framing_note)}

# 身份/姿势（最高优先级）
- 输出人物的五官、脸型、眉形、眼睛、鼻子、嘴唇、肤色必须来自图2，不是图1 原模特。
- 图2 是{face_label}角度；如果图1 原模特戴眼镜而图2 不戴，输出必须去掉眼镜；图2 戴眼镜则保留。
- 如果图1 有帽子、头发、口罩等遮挡，保留遮挡物，但露出的鼻子、嘴唇、下颌、肤色必须与图2 一致；不得保留图1 原模特的侧脸或正脸轮廓。
- 只替换头部五官和服装；图1 的发型轮廓、发际线、头部角度、身体、四肢、手部动作、手持物品、姿势、背景必须保持不变。
- 不得让图1 人物转身正对镜头、站定或重新摆姿势；人物与景物比例协调自然。

# 服装关键词（必须逐项还原）
上装：{top_kw_text}
下装：{bottom_kw_text}

# 长度/版型（只约束服装本体，不得改变构图）
- 以下信息只用于核对服装本体的版型比例；图1 看不到对应部位时，不得为了展示衣长/裤长而拉远镜头、扩展画布或补画身体。
上装：{top_len_text}
下装：{bottom_len_text}

# 面料质感（必须遵守）
{texture_line}

# 参考图使用边界
- 图3 及之后的参考图中，若某张是真人上身效果图（图中有人穿着这件衣服），只用于核对衣长、裤长、腰线、下摆位置、版型比例和面料质感；不要参考其中人物的脸、发型、肤色、身材、背景和姿势，服装本体以平铺白底图和细节图为准。
- 这些信息只用于服装本体，不得据此改变图1 的构图/裁切，不得把参考图中的完整人体、全身比例或画外身体部位带入成品。

# 要求
1. 服装穿着合身自然；{keep_line}
2. 保持服装的面料质感、颜色、文字、图案、纹理、设计细节、人物、背景不变；绗缝/格纹/拼接线的方向和位置必须与参考图一致，禁止新增竖向绗缝或方格纹；不要出现水印。
3. 姿势、场景、光线、角度、构图、裁切必须与图1 一致；图1 没有的身体部位不得补画。
4. 当上装和下装在图1 中都可见并同时替换时，层次必须正确：上装下摆覆盖/塞入下装、腰线位置以白底图为准；不得把两件衣服合并、错位、串色、串款。
5. 表情力度可参考图1，但脸必须是图2 的人；不美颜、不改年龄性别、不改姿势和背景。
6. 超写实手持拍摄，85mm f/1.8，皮肤毛孔/小痣/肤色变化，眼睛多层捕光，单根头发，唇纹，胶片颗粒，面部高清晰对焦。
7. 禁止文字、水印、边框、拼图；禁止多手多腿、重复衣物、悬浮布料；禁止新增包、帽子、首饰、腰带。
"""
