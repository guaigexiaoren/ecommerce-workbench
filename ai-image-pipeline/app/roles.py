"""货号衣服图的角色扫描与任务类型判断。只做路径与角色，不调用模型。"""
from __future__ import annotations

import os
from dataclasses import dataclass, asdict
from pathlib import Path

from .util import is_ignored, is_image, list_images, natural_key

TOP = "上装"
BOTTOM = "下装"
SET = "套装"
TASK_TYPES = (TOP, BOTTOM, SET)

FACE_DIR = "人脸图"
MODEL_DIR = "模特图"
CLOTHING_DIR = "衣服图"
WHOLE_DIR = "白底图"
WHOLE_EFFECT_DIR = "上身效果"
DETAIL_DIR = "细节"
AI_DIR = "AI成品"
PAUSE_FILE = "_暂缓.txt"

DETAIL_ROLES = (
    "领口", "门襟", "袖口", "下摆", "肩部",
    "腰头", "裤脚", "裆部", "侧缝", "后袋",
    "口袋", "拉链", "纽扣", "图案", "走线", "面料",
)
DETAIL_ALIASES = {"裤头": "腰头"}
DETAIL_PRIORITY = {name: i for i, name in enumerate(DETAIL_ROLES)}


@dataclass
class RoleImage:
    task_type: str
    part: str          # 上装/下装/无
    group: str         # 整体(白底图)/上身效果/细节
    role: str          # 正面/背面/领口...
    path: str
    sha256: str = ""

    def as_dict(self) -> dict:
        return asdict(self)


def _whole_role(path: Path, index: int) -> str:
    name = path.stem
    if "正面" in name or "front" in name.lower():
        return "正面"
    if "背面" in name or "back" in name.lower():
        return "背面"
    return f"整体{index}"


def _scan_part(base: Path, task_type: str, part: str) -> tuple[list[RoleImage], list[str]]:
    """读 白底图/ 和 细节/<角色>/；返回角色图片和未知目录名。"""
    roles: list[RoleImage] = []
    unknown: list[str] = []
    if not base.is_dir():
        return roles, unknown

    whole_images = list_images(base / WHOLE_DIR)
    for idx, path in enumerate(whole_images, start=1):
        roles.append(RoleImage(task_type, part, "整体", _whole_role(path, idx), str(path)))

    detail_root = base / DETAIL_DIR
    if detail_root.is_dir():
        # 细节根目录下直接放的图片：不丢，标为“其他”
        for idx, path in enumerate(list_images(detail_root), start=1):
            roles.append(RoleImage(task_type, part, "细节", f"其他{idx}", str(path)))
        for child in sorted(detail_root.iterdir(), key=lambda p: natural_key(p.name)):
            if not child.is_dir() or is_ignored(child.name):
                continue
            role = DETAIL_ALIASES.get(child.name, child.name)
            if role not in DETAIL_ROLES:
                unknown.append(child.name)
                continue
            for path in list_images(child):
                roles.append(RoleImage(task_type, part, "细节", role, str(path)))
    return roles, unknown


def balance_details(details: list[dict], limit: int, parts: list[str]) -> list[dict]:
    """按 part 轮询取细节，避免套装的某一边被另一边挤掉。"""
    if limit <= 0:
        return []
    groups: dict[str, list[dict]] = {}
    for item in details:
        groups.setdefault(item.get("part") or "", []).append(item)
    for items in groups.values():
        items.sort(key=lambda r: (DETAIL_PRIORITY.get(r.get("role"), 99), r.get("path", "")))
    order = [p for p in parts if groups.get(p)]
    order += [p for p in groups if p not in order]
    picked: list[dict] = []
    while len(picked) < limit:
        progressed = False
        for part in order:
            if groups[part]:
                picked.append(groups[part].pop(0))
                progressed = True
                if len(picked) >= limit:
                    break
        if not progressed:
            break
    return picked


def _worn_roles(base: Path, task_type: str, part: str,
                fallback_bases: tuple[Path, ...] = ()) -> list[RoleImage]:
    """读 上身效果/。套装的上装+下装共用一张时，从 衣服图/上身效果/ 只读一次。"""
    for directory in (base / WHOLE_EFFECT_DIR,
                      *(item / WHOLE_EFFECT_DIR for item in fallback_bases)):
        images = list_images(directory)
        if images:
            return [
                RoleImage(task_type, part, WHOLE_EFFECT_DIR, WHOLE_EFFECT_DIR, str(path))
                for path in images
            ]
    return []


def has_images(directory: Path) -> bool:
    """目录（含子目录）里是否至少有一张有效图片。空目录、Thumbs.db 不算。"""
    if not directory.is_dir():
        return False
    for _root, dirs, files in os.walk(directory):
        dirs[:] = [name for name in dirs if not is_ignored(name)]
        if any(is_image(name) and not is_ignored(name) for name in files):
            return True
    return False


def _part_has_refs(part_dir: Path) -> bool:
    """只看真正参与生成的 白底图/细节，避免随手放的图片误判类型。"""
    return has_images(part_dir / WHOLE_DIR) or has_images(part_dir / DETAIL_DIR)


def detect_task_type(sku_dir: Path) -> str | None:
    """按 衣服图/上装、衣服图/下装 里有没有可用的服装参考图判断任务类型。"""
    base = sku_dir / CLOTHING_DIR
    has_top = _part_has_refs(base / TOP)
    has_bottom = _part_has_refs(base / BOTTOM)
    if has_top and has_bottom:
        return SET
    if has_top:
        return TOP
    if has_bottom:
        return BOTTOM
    return None


def scan_roles(sku_dir: Path, task_type: str) -> tuple[list[RoleImage], list[str]]:
    """扫描一个货号文件夹的 衣服图/。只支持 货号/衣服图/上装|下装 结构。"""
    base = sku_dir / CLOTHING_DIR
    unknown: list[str] = []
    roles: list[RoleImage] = []

    if task_type == SET:
        for part in (TOP, BOTTOM):
            part_dir = base / part
            if part_dir.is_dir():
                got, bad = _scan_part(part_dir, task_type, part)
                roles.extend(got)
                unknown.extend(f"{part}/{name}" for name in bad)
        # 套装的上身效果是一张整套图，放 衣服图/上身效果/；
        # 兼容放在 上装/下身 下的写法
        roles.extend(_worn_roles(base, task_type, SET, (base / TOP, base / BOTTOM)))
        if not any((base / part).is_dir() for part in (TOP, BOTTOM)):
            unknown.append("套装未分上装/下装")
    else:
        part_dir = base / task_type
        if part_dir.is_dir():
            got, bad = _scan_part(part_dir, task_type, task_type)
            roles.extend(got)
            roles.extend(_worn_roles(base, task_type, task_type, (part_dir,)))
            unknown.extend(bad)
        else:
            unknown.append(f"缺少目录:{task_type}")

    return roles, unknown


def counts(roles: list[RoleImage]) -> dict:
    whole = sum(1 for r in roles if r.group == "整体")
    detail = sum(1 for r in roles if r.group == "细节")
    return {"whole": whole, "detail": detail, "total": len(roles)}


def check_counts(cfg, roles: list[RoleImage], model_count: int, face_count: int) -> list[str]:
    """返回不足项；空列表表示可以开始。"""
    c = counts(roles)
    errors: list[str] = []
    if model_count < cfg.min_model_images:
        errors.append("model_too_few")
    if c["whole"] < cfg.min_whole_images:
        errors.append("whole_missing")
    if c["detail"] < cfg.min_detail_images:
        errors.append("detail_too_few")
    if c["total"] < cfg.min_clothing_images:
        errors.append("clothing_too_few")
    if face_count < cfg.min_face_images:
        errors.append("face_too_few")
    return errors


def overall_rank(role: str) -> int:
    """白底图顺序：正面 → 背面 → 其他补充图。"""
    return {"正面": 0, "背面": 1}.get(role, 2)


def sort_roles(roles: list[RoleImage]) -> list[RoleImage]:
    """白底图优先、正面/背面、上身效果、细节按角色优先级、同角色自然序。"""
    def key(r: RoleImage):
        group = {"整体": 0, WHOLE_EFFECT_DIR: 1}.get(r.group, 2)
        whole = overall_rank(r.role)
        detail = DETAIL_PRIORITY.get(r.role, 99)
        return (group, whole, detail, natural_key(Path(r.path).name))

    return sorted(roles, key=key)


def model_images(sku_dir: Path) -> list[Path]:
    """模特图只读顶层；模特图/备选/ 子目录会被忽略。"""
    return list_images(sku_dir / MODEL_DIR)
