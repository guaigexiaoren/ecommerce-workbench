"""水印审计：先批量文本检查，只把 flagged 图放进 需二次调整/。

设计目标：省图片编辑费。审计是文本调用（一批最多 6 张），只有真的检测到
底部水印/圆形 logo 的图才复制到 `AI成品/需二次调整/`，命名带 `_AI_去水印`，
后续由 `confirm_workflow.py --stage second` 执行付费去水印。
"""
from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from . import api88, db
from .config import Config
from .prompts import build_chat_body
from .util import is_image, natural_key

PROMPT = """你是图片检查员。下面按顺序给你 {n} 张电商成品图。
只看每张图最下方约 15% 的区域（人物脚边/地面）。判断该区域是否仍有白色或浅色的
品牌/活动文字水印（例如 "LUQINGYI FALL/WINTER 2025" 或 2026、"CESTM"），
或人物脚边的圆形小 logo。图片其他位置（车窗反射、背景招牌、包或鞋上的正常 logo）不算水印。
只输出 JSON 数组，不要解释，不要 Markdown 代码围栏。格式：
[{{"index": 1, "has_watermark": true}}, {{"index": 2, "has_watermark": false}}]
每张图必须有一项。"""


def parse_list(text: str) -> list | None:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, list) else None
    except Exception:
        pass
    start = text.find("[")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(text)):
        ch = text[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        else:
            if ch == '"':
                in_string = True
            elif ch == "[":
                depth += 1
            elif ch == "]":
                depth -= 1
                if depth == 0:
                    try:
                        obj = json.loads(text[start:i + 1])
                        return obj if isinstance(obj, list) else None
                    except Exception:
                        return None
    return None


def _base_stem(path: Path) -> str:
    return path.name.rsplit(".", 1)[0].split("_AI", 1)[0]


def scan_candidates(source: Path, skus=None, include_review: bool = False) -> list[Path]:
    """找出还没去水印、也没进确认图的生成成品。"""
    source = Path(source)
    wanted = set(skus or [])
    out: list[Path] = []
    for sku_dir in sorted(source.iterdir(), key=lambda p: natural_key(p.name)):
        if not sku_dir.is_dir():
            continue
        if wanted and sku_dir.name not in wanted:
            continue
        ai = sku_dir / "AI成品"
        dirs = [ai / "成功对比图"]
        if include_review:
            dirs.append(ai / "人工审核")
        for directory in dirs:
            if not directory.is_dir():
                continue
            for path in sorted(directory.iterdir(), key=lambda p: natural_key(p.name)):
                if not path.is_file() or not is_image(path.name):
                    continue
                if "_AI" not in path.name or "_对比" in path.name or "_已处理" in path.name:
                    continue
                if "_去水印" in path.name:
                    continue
                stem = path.name.rsplit(".", 1)[0]
                base = _base_stem(path)
                if any((ai / "需二次调整").glob(f"{stem}_去水印.*")):
                    continue
                if any((ai / "确认图").glob(f"{base}_AI_已处理_*去水印*")):
                    continue
                out.append(path)
    return out


def route_flagged(flagged: list[Path], dry_run: bool = False,
                  force: bool = False) -> list[Path]:
    routed: list[Path] = []
    for path in flagged:
        ai = path.parent.parent
        stem = path.name.rsplit(".", 1)[0]
        dest = ai / "需二次调整" / f"{stem}_去水印{path.suffix}"
        if dest.exists() and not force:
            continue
        if not dry_run:
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, dest)
        routed.append(dest)
    return routed


def audit_images(conn, cfg: Config, paths: list[Path], batch_size: int = 6) -> dict[str, bool]:
    results: dict[str, bool] = {}
    for start in range(0, len(paths), batch_size):
        batch = paths[start:start + batch_size]
        text = f"[TASK:WATERMARK_AUDIT]\n{PROMPT.format(n=len(batch))}"
        body = build_chat_body(cfg, cfg.llm_model, text, [str(p) for p in batch])
        result = api88.paid_chat(
            conn, cfg,
            task_id=None, stage="watermark_audit", attempt=0,
            model=cfg.llm_model, body=body, expect="text",
        )
        if result.state != "succeeded":
            raise RuntimeError(f"水印审计失败({result.state}): {result.error}")
        parsed = parse_list(result.text)
        if not parsed:
            raise RuntimeError(f"水印审计 JSON 解析失败: {result.text[:200]}")
        by_index = {
            int(item.get("index", 0)): bool(item.get("has_watermark"))
            for item in parsed if isinstance(item, dict)
        }
        for index, path in enumerate(batch, start=1):
            # 模型漏项时按“可能有水印”处理，宁可多审一次，不静默放行。
            results[str(path)] = by_index.get(index, True)
    return results


def audit_project(conn, cfg: Config, source: Path, skus=None,
                  include_review: bool = False, dry_run: bool = False,
                  force: bool = False) -> dict:
    candidates = scan_candidates(source, skus, include_review)
    if dry_run:
        return {
            "dry_run": True,
            "candidates": len(candidates),
            "files": [str(p) for p in candidates],
        }
    results = audit_images(conn, cfg, candidates)
    flagged = [Path(p) for p, has in results.items() if has]
    routed = route_flagged(flagged, dry_run=False, force=force)
    return {
        "dry_run": False,
        "candidates": len(candidates),
        "checked": len(results),
        "flagged": len(flagged),
        "routed": [str(p) for p in routed],
    }
