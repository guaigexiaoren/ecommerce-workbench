"""确认图发现、自然排序与自定义顺序。"""
from __future__ import annotations

import json
import os
from pathlib import Path

from .util import atomic_write, natural_key, now_iso

ORDER_FILE = ".confirm_order.json"
CONFIRM_DIR = "确认图"
IMAGE_SUFFIXES = (".jpg", ".jpeg", ".png")


def confirm_dir(sku_dir: Path) -> Path:
    return Path(sku_dir) / "AI成品" / CONFIRM_DIR


def order_path(sku_dir: Path) -> Path:
    return confirm_dir(sku_dir) / ORDER_FILE


def item_key(name: str) -> str:
    return str(name).split("_AI", 1)[0]


def _discover(sku_dir: Path) -> list[Path]:
    root = confirm_dir(sku_dir)
    try:
        with os.scandir(root) as it:
            entries = list(it)
    except OSError:
        return []
    chosen = {}
    for entry in entries:
        name = entry.name
        if Path(name).suffix.lower() not in IMAGE_SUFFIXES:
            continue
        try:
            if not entry.is_file():
                continue
            st = entry.stat()
        except OSError:
            continue
        path = Path(entry.path)
        stem = item_key(name)
        score = 1 if "_已处理" in name else 0
        candidate = (score, st.st_mtime, path)
        if stem not in chosen or candidate[:2] > chosen[stem][:2]:
            chosen[stem] = candidate
    return sorted(
        (candidate[2] for candidate in chosen.values()),
        key=lambda x: natural_key(x.name),
    )


def read_order_keys(sku_dir: Path) -> list[str]:
    path = order_path(sku_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return []
    values = raw.get("keys") if isinstance(raw, dict) else raw
    if not isinstance(values, list):
        return []
    keys, seen = [], set()
    for value in values:
        if not isinstance(value, str):
            continue
        key = value.strip()
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


def ordered_confirmed_images(sku_dir: Path) -> list[Path]:
    images = _discover(sku_dir)
    if not images:
        return []
    by_key = {item_key(p.name): p for p in images}
    ordered, seen = [], set()
    for key in read_order_keys(sku_dir):
        if key in by_key and key not in seen:
            ordered.append(by_key[key])
            seen.add(key)
    for path in images:
        key = item_key(path.name)
        if key not in seen:
            ordered.append(path)
            seen.add(key)
    return ordered


def ordered_confirmed_keys(sku_dir: Path) -> list[str]:
    return [item_key(p.name) for p in ordered_confirmed_images(sku_dir)]


def confirm_key_set(sku_dir: Path) -> set[str]:
    return {item_key(p.name) for p in _discover(sku_dir)}


def order_mtime(sku_dir: Path) -> float:
    try:
        return order_path(sku_dir).stat().st_mtime
    except OSError:
        return 0.0


def needs_detail_rebuild(sku_dir: Path, detail_jpg: Path) -> bool:
    try:
        return order_mtime(sku_dir) > detail_jpg.stat().st_mtime
    except OSError:
        return False


def write_order_keys(sku_dir: Path, keys: list[str]) -> None:
    target = order_path(sku_dir)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {"keys": list(keys), "updated_at": now_iso()}
    atomic_write(target, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
