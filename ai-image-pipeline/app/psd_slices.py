"""PSD/PSB 模板参考线切片解析与详情页切片元数据。"""
from __future__ import annotations

import json
import struct
from pathlib import Path

from .util import atomic_write

GUIDE_RESOURCE_ID = 0x408
LEGACY_SLICE_COUNT = 15


def read_psd_canvas(path: str | Path) -> tuple[int, int]:
    """返回 PSD/PSB 的 (width, height)。"""
    with Path(path).open("rb") as f:
        header = f.read(26)
        if len(header) < 26 or header[:4] != b"8BPS":
            raise ValueError(f"不是有效的 PSD/PSB: {path}")
        version = struct.unpack(">H", header[4:6])[0]
        if version not in (1, 2):
            raise ValueError(f"不支持的 PSD 版本 {version}: {path}")
        height, width = struct.unpack(">II", header[14:22])
        return int(width), int(height)


def _read_resource(path: Path, target_id: int) -> bytes | None:
    with path.open("rb") as f:
        header = f.read(26)
        if len(header) < 26 or header[:4] != b"8BPS":
            raise ValueError(f"不是有效的 PSD/PSB: {path}")
        f.seek(26)
        color_len_raw = f.read(4)
        if len(color_len_raw) < 4:
            return None
        color_len = struct.unpack(">I", color_len_raw)[0]
        f.seek(color_len, 1)
        res_len_raw = f.read(4)
        if len(res_len_raw) < 4:
            return None
        res_len = struct.unpack(">I", res_len_raw)[0]
        data = f.read(res_len)
    off = 0
    while off + 12 <= len(data):
        if data[off:off + 4] != b"8BIM":
            break
        rid = struct.unpack(">H", data[off + 4:off + 6])[0]
        off += 6
        if off >= len(data):
            break
        name_len = data[off]
        off += 1 + name_len
        if (1 + name_len) % 2:
            off += 1
        if off + 4 > len(data):
            break
        size = struct.unpack(">I", data[off:off + 4])[0]
        off += 4
        if off + size > len(data):
            break
        value = data[off:off + size]
        if rid == target_id:
            return value
        off += size + (size % 2)
    return None


def read_horizontal_guides(path: str | Path) -> list[int]:
    """解析图像资源 0x408 内的水平参考线，返回画布内整数 y 坐标。"""
    path = Path(path)
    _, height = read_psd_canvas(path)
    data = _read_resource(path, GUIDE_RESOURCE_ID)
    if not data or len(data) < 16:
        return []
    version, _, _, count = struct.unpack(">IIII", data[:16])
    if version not in (1, 2):
        return []
    entry_size = 5
    if 16 + count * entry_size > len(data):
        return []
    values = set()
    for i in range(count):
        off = 16 + i * entry_size
        loc, direction = struct.unpack(">IB", data[off:off + entry_size])
        if direction != 1:  # 1 = 水平参考线
            continue
        y = int(round(loc / 32.0))
        if 0 < y < height:
            values.add(y)
    return sorted(values)


def template_slice_bounds(path: str | Path) -> tuple[int, int, list[tuple[int, int]]]:
    """按模板参考线生成连续切片边界：[(top, bottom), ...]。"""
    width, height = read_psd_canvas(path)
    ys = [0] + read_horizontal_guides(path) + [height]
    clean: list[int] = []
    for y in ys:
        y = max(0, min(height, int(y)))
        if not clean or y > clean[-1]:
            clean.append(y)
    bounds = [(a, b) for a, b in zip(clean, clean[1:]) if b > a]
    return width, height, bounds


def map_y(y: float, cuts, extend_y: int = 0, extend_dy: int = 0) -> int:
    """把模板坐标映射为删除裁切区间/插入扩展行后的输出坐标。"""
    extra = extend_dy if extend_y and y > extend_y else 0
    removed = 0
    for a, b in sorted(cuts):
        if y >= b:
            removed += b - a
        elif y > a:
            return max(0, round(a - removed + extra))
    return max(0, round(y - removed + extra))


def map_slice_bounds(path: str | Path, cuts, extend_y: int = 0,
                     extend_dy: int = 0,
                     crop_height: int | None = None) -> list[tuple[int, int]]:
    """按模板参考线切片，并映射到裁切/扩展后的最终详情页高度。"""
    width, height = read_psd_canvas(path)
    ys = [0] + read_horizontal_guides(path) + [height]
    limit = crop_height if crop_height is not None else map_y(
        height, cuts, extend_y, extend_dy
    )
    mapped: list[int] = []
    for y in ys:
        value = map_y(y, cuts, extend_y, extend_dy)
        value = max(0, min(limit, value))
        if not mapped or value > mapped[-1]:
            mapped.append(value)
    if not mapped or mapped[0] != 0:
        mapped.insert(0, 0)
    if mapped[-1] != limit:
        mapped.append(limit)
    return [(a, b) for a, b in zip(mapped, mapped[1:]) if b > a]


def sidecar_path(detail_jpg: str | Path) -> Path:
    detail_jpg = Path(detail_jpg)
    return detail_jpg.parent / f"{detail_jpg.stem}.slices.json"


def write_slice_sidecar(detail_jpg: str | Path, template: str | Path,
                        width: int, height: int,
                        bounds: list[tuple[int, int]]) -> Path:
    path = sidecar_path(detail_jpg)
    payload = {
        "template": str(template),
        "width": int(width),
        "height": int(height),
        "bounds": [[int(a), int(b)] for a, b in bounds],
    }
    atomic_write(path, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))
    return path


def read_slice_sidecar(detail_jpg: str | Path) -> list[tuple[int, int]] | None:
    path = sidecar_path(detail_jpg)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        raw = payload.get("bounds") if isinstance(payload, dict) else None
        if not isinstance(raw, list) or not raw:
            return None
        bounds: list[tuple[int, int]] = []
        last = 0
        for item in raw:
            if not isinstance(item, list) or len(item) != 2:
                return None
            top, bottom = int(item[0]), int(item[1])
            if top != last or bottom <= top:
                return None
            bounds.append((top, bottom))
            last = bottom
        height = payload.get("height")
        if height is not None and int(height) != last:
            return None
        return bounds
    except (OSError, ValueError, TypeError):
        return None


def expected_slice_count(detail_jpg: str | Path) -> int:
    bounds = read_slice_sidecar(detail_jpg)
    return len(bounds) if bounds else LEGACY_SLICE_COUNT
