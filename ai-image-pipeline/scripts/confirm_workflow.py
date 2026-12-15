#!/usr/bin/env python3
"""确认图工作流：需二次调整 → 确认图 → 套比例 → 详情页。

默认只做前两个阶段；详情页用 --stage detail。
用 ./scripts/py.sh 运行（需要 PIL / insightface / Photoshop）。
"""
from __future__ import annotations

import argparse
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402
from app import psd_slices  # noqa: E402
from app.config import load_config  # noqa: E402
from app.confirm_order import needs_detail_rebuild, ordered_confirmed_images  # noqa: E402
from app.detail_info import read_detail_info  # noqa: E402
from app.watermark_audit import audit_project  # noqa: E402

PSD_ROOT = Path("/Volumes/AI作图/内部项目/AI 项目/固定资料库")
DEFAULT_FONT = "AlibabaPuHuiTi_3_65_Medium"
RATIO_PSD_ROOT = PSD_ROOT / "主图比例"
RATIOS = {
    "1比1": "1比1.psd",
    "3比4": "3比4.psd",
    "9比16": "9比16.psd",
}
WATERMARK_PROMPT = (
    "Remove ALL white text at the bottom edge, including every letter of the brand name "
    "and the season/year (2025 or 2026), and remove the small circular logo near the shoe. "
    "Erase all letters completely; do not leave partial letters. Reconstruct the background "
    "naturally. Keep the person, clothing, pose, background, crop and lighting exactly "
    "unchanged. Output one photorealistic image."
)
DETAIL_TEMPLATE = PSD_ROOT / "详情页" / "浪清详情页(模板).psb"
DETAIL_TEMPLATE_OVERRIDE: Path | None = None
WORK_ROOT = Path("run") / "confirm_work"
DETAIL_HIDE = [
    "首屏1",
    "白底1", "白底2", "白底3", "白底4", "白底5", "白底6",
    "细节1", "细节2", "细节3", "细节4",
    "模特1", "模特2", "模特3", "模特4", "模特5", "模特6",
    "模特7", "模特8", "模特9", "模特10",
]
DETAIL_SLOTS = {
    "首屏1": (-1, 37, 1443, 1928),
    "白底1": (88, 4000, 621, 587),
    "白底2": (742, 4000, 621, 587),
    "白底3": (88, 4626, 621, 588),
    "白底4": (742, 4626, 621, 588),
    "白底5": (88, 5249, 621, 587),
    "白底6": (742, 5249, 621, 587),
    "细节1": (99, 5990, 1241, 746),
    "细节2": (99, 6751, 1241, 746),
    "细节3": (99, 7512, 477, 478),
    "细节4": (603, 7512, 737, 478),
    "模特1": (-4, 8282, 1449, 1917),
    "模特2": (-4, 10317, 1449, 1917),
    "模特3": (-4, 12358, 1449, 1917),
    "模特4": (-4, 14386, 1449, 1917),
    "模特5": (-4, 16426, 1449, 1917),
    "模特6": (-4, 18460, 1449, 1917),
    "模特7": (-4, 20508, 1449, 1917),
    "模特8": (-4, 22536, 1449, 1917),
    "模特9": (-4, 24576, 1449, 1917),
    "模特10": (-4, 26610, 1449, 1917),
}
DETAIL_CANVAS_HEIGHT = 32054
SIZE_CHART_RECT = (56, 3085, 1325, 483)
SIZE_CHART_WIDTH = SIZE_CHART_RECT[2]
SIZE_CHART_MIN_HEIGHT = SIZE_CHART_RECT[3]
SIZE_CHART_MAX_HEIGHT = 1800
SIZE_CHART_BOTTOM = SIZE_CHART_RECT[1] + SIZE_CHART_RECT[3]

# 君君模板（1500x33986 PSB）：15 个模特槽、1 个首屏；细节/尺码/信息组不显示。
JUNJUN_CANVAS_HEIGHT = 33986
JUNJUN_MODEL_TOPS = tuple(3873 + i * 2060 for i in range(14))  # 模特展示2..15
JUNJUN_MODEL_BOTTOM = 32654
JUNJUN_BRAND_BOTTOM = 3564
JUNJUN_MODEL_LABEL_TOP = 3687
JUNJUN_BUYER_TOP = 32789
JUNJUN_COPY_TOP = 2256
JUNJUN_HIDE_ALL = tuple(
    [f"模特展示{i}" for i in range(1, 16)]
    + ["细节展示", "尺码参考", "颜色信息/面料信息"]
)
MANUAL_MARK = "AI处理不了"
WHITE_ROW_TOPS = (4000, 4626, 5249)
WHITE_BOTTOM = 5836
DETAIL_TOPS = (5990, 6751, 7512)
DETAIL_BOTTOM = 7990
MODEL_LABEL_TOP = 8135
MODEL_TOPS = (8282, 10317, 12358, 14386, 16426, 18460,
              20508, 22536, 24576, 26610)
MODEL_BOTTOM = 28527
DETAIL_GROUPS = {
    "首屏1": "首屏",
    "白底1": "白底", "白底2": "白底", "白底3": "白底",
    "白底4": "白底", "白底5": "白底", "白底6": "白底",
    "细节1": "细节", "细节2": "细节", "细节3": "细节", "细节4": "细节",
    "模特1": "模特展示", "模特2": "模特展示", "模特3": "模特展示",
    "模特4": "模特展示", "模特5": "模特展示", "模特6": "模特展示",
    "模特7": "模特展示", "模特8": "模特展示", "模特9": "模特展示",
    "模特10": "模特展示",
    "尺码图": "尺码表",
}


def load_env() -> None:
    """载入 API key 环境文件；只补缺失项，不打印任何值。"""
    path = Path.home() / ".config" / "ai-image-pipeline" / "env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key and key.replace("_", "").isalnum() and key not in os.environ:
            os.environ[key] = value


def parse_second(name: str):
    base = name.rsplit(".", 1)[0]
    if "_AI" not in base:
        return None
    stem, rest = base.split("_AI", 1)
    rest = rest.lstrip("_")
    tokens = [x for x in rest.split("_") if x]
    actions = [x for x in ("去水印", "换人脸") if x in tokens]
    return stem, actions, rest


def _run(cmd, cwd=ROOT, timeout=None):
    return subprocess.run(cmd, cwd=str(cwd), text=True, capture_output=True,
                          timeout=timeout)


def _last_json(text: str):
    for line in reversed((text or "").splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except ValueError:
                pass
    return {}


def run_image_edit(config: Path, source: Path, out: Path, primary: str,
                   prompt: str, stage: str) -> dict:
    """单次图片编辑；重试和切模型统一交给 paid_chat。"""
    cmd = [
        sys.executable, str(ROOT / "scripts" / "remove_watermark.py"),
        "--config", str(config), "--task", "0",
        "--source", str(source), "--out", str(out),
        "--model", primary, "--prompt", prompt, "--stage", stage,
        "--timeout", "360",
    ]
    try:
        proc = _run(cmd, timeout=420)
    except subprocess.TimeoutExpired:
        return {"ok": False, "attempts": [{
            "model": primary, "ok": False, "state": "timeout",
            "http_status": None, "error": "subprocess timeout",
        }], "stdout": "", "stderr": ""}
    info = _last_json(proc.stdout)
    ok = proc.returncode == 0 and out.is_file()
    return {
        "ok": ok, "model": primary,
        "attempts": [{
            "model": primary, "ok": ok, "state": info.get("state"),
            "http_status": info.get("http_status"),
            "error": (info.get("error") or "")[-500:],
        }],
        "stdout": proc.stdout[-2000:], "stderr": proc.stderr[-2000:],
    }


def run_watermark(config: Path, source: Path, out: Path, primary: str) -> dict:
    return run_image_edit(config, source, out, primary, WATERMARK_PROMPT, "watermark_remove")


def _archive_source(src: Path, sku: str) -> None:
    """从 NAS 移除已处理/重复的源文件，本地留一份，不写 NAS 子目录。"""
    dst_dir = WORK_ROOT / "deleted_originals" / sku
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst = dst_dir / src.name
    if dst.exists():
        dst = dst_dir / f"{src.stem}_{datetime.now():%H%M%S}{src.suffix}"
    shutil.move(str(src), str(dst))


def _manual_reason(info: dict) -> str:
    for step in info.get("steps", []):
        if step.get("action") == "换人脸" and not step.get("ok"):
            data = step.get("data") or {}
            error = str(data.get("error") or "").strip()
            if error:
                return error[:30]
            sim = data.get("sim_target")
            if sim is not None:
                return f"换脸相似度{sim}"
            return "本地换脸未通过"
        if step.get("action") == "去水印" and not step.get("ok"):
            return "去水印失败"
    return "处理异常"


def _rename_manual(src: Path, reason: str) -> Path:
    reason = re.sub(r'[\\/:*?"<>|\s]+', "", reason)[:30] or "QC未通过"
    dst = src.with_name(f"{src.stem}__{MANUAL_MARK}_{reason}{src.suffix}")
    if dst.exists():
        dst = src.with_name(
            f"{src.stem}__{MANUAL_MARK}_{reason}_{datetime.now():%H%M%S}{src.suffix}"
        )
    src.rename(dst)
    return dst


def _write_json(path: Path, data: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _normalize_jpeg(src: Path, out: Path) -> Path:
    with Image.open(src) as im:
        if im.format == "JPEG":
            return src
        im.convert("RGB").save(out, format="JPEG", quality=95)
    return out


def _second_project(sku_dir: Path, cfg) -> str:
    try:
        return sku_dir.resolve().relative_to(Path(cfg.root).resolve()).parts[0]
    except (ValueError, IndexError):
        return sku_dir.parent.name


def _second_job(sku_dir: Path, path: Path, actions, cfg, force: bool):
    confirm = sku_dir / "AI成品" / "确认图"
    stem = path.name.rsplit(".", 1)[0].split("_AI", 1)[0]
    target_stem = f"{stem}_AI_已处理_{'_'.join(actions)}"
    existing = [
        p for p in confirm.glob(f"{target_stem}.*")
        if p.suffix.lower() in (".jpg", ".jpeg", ".png")
    ]
    if existing and not force:
        _archive_source(path, sku_dir.name)
        return {"status": "skip"}
    work = WORK_ROOT / sku_dir.name
    work.mkdir(parents=True, exist_ok=True)
    (work / f"{path.stem}.json").unlink(missing_ok=True)
    return {
        "sku_dir": sku_dir, "path": path, "actions": actions,
        "stem": stem, "target_stem": target_stem, "confirm": confirm,
        "work": work, "current": path, "ok": True, "project": _second_project(sku_dir, cfg),
        "info": {"source": str(path), "actions": actions, "steps": []},
    }


def _run_second_watermark(job: dict, config: Path, cfg) -> None:
    if "去水印" not in job["actions"]:
        return
    wm = job["work"] / f"{job['stem']}_wm.jpg"
    step = run_watermark(config, job["current"], wm, cfg.watermark_model)
    job["info"]["steps"].append({"action": "去水印", **step})
    if not step["ok"]:
        job["ok"] = False
        return
    job["current"] = _normalize_jpeg(
        wm, job["work"] / f"{job['stem']}_wm_norm.jpg",
    )


def _run_second_swaps(jobs: list[dict], config: Path) -> None:
    swap_jobs = [j for j in jobs if j["ok"] and "换人脸" in j["actions"]]
    if not swap_jobs:
        return
    payload = {"jobs": []}
    for idx, job in enumerate(swap_jobs):
        face_dir = job["work"] / f"{job['stem']}_face"
        face_dir.mkdir(parents=True, exist_ok=True)
        job["swap_id"] = str(idx)
        job["swap_out"] = face_dir / "face.jpg"
        payload["jobs"].append({
            "id": job["swap_id"], "image": str(job["current"]),
            "out": str(job["swap_out"]), "project": job["project"],
        })
    # 文件名带 PID，避免两个项目/进程同时跑 second 时互相覆盖。
    suffix = str(os.getpid())
    jobs_path = WORK_ROOT / f"swap_jobs_{suffix}.json"
    summary_path = WORK_ROOT / f"swap_summary_{suffix}.json"
    _write_json(jobs_path, payload)
    summary_path.unlink(missing_ok=True)
    try:
        try:
            proc = _run([
                sys.executable, str(ROOT / "scripts" / "swap_batch.py"),
                "--config", str(config), "--jobs", str(jobs_path),
                "--summary", str(summary_path),
            ])
        except Exception as exc:  # noqa: BLE001
            for job in swap_jobs:
                job["ok"] = False
                job["info"]["steps"].append({
                    "action": "换人脸", "ok": False,
                    "data": {"status": "failed", "error": str(exc)},
                    "stdout": "", "stderr": "",
                })
            return
        results: dict[str, dict] = {}
        try:
            data = json.loads(summary_path.read_text(encoding="utf-8"))
            results = {str(x.get("id")): x for x in data.get("results", [])}
        except (OSError, ValueError):
            results = {}
    finally:
        jobs_path.unlink(missing_ok=True)
        summary_path.unlink(missing_ok=True)
    for job in swap_jobs:
        result = results.get(job["swap_id"]) or {
            "status": "failed", "error": "swap batch 没有返回结果",
        }
        step = {
            "ok": result.get("status") == "pass",
            "data": result,
            "stdout": proc.stdout[-2000:],
            "stderr": proc.stderr[-2000:],
        }
        job["info"]["steps"].append({"action": "换人脸", **step})
        if step["ok"]:
            job["current"] = job["swap_out"]
        else:
            job["ok"] = False


def _finish_second_job(job: dict) -> str:
    info = job["info"]
    path = job["path"]
    work = job["work"]
    if job["ok"]:
        target = job["confirm"] / f"{job['target_stem']}{job['current'].suffix.lower()}"
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(job["current"], target)
        info.update(status="pass", output=str(target))
        _write_json(work / f"{path.stem}.json", info)
        _archive_source(path, job["sku_dir"].name)
        print(f"{job['sku_dir'].name}/{path.name}: pass -> {target.name}", flush=True)
        return "ok"
    reason = _manual_reason(info)
    info.update(status="manual", reason=reason)
    _write_json(work / f"{path.stem}.json", info)
    renamed = _rename_manual(path, reason)
    print(f"{job['sku_dir'].name}/{path.name}: manual -> {renamed.name} ({reason})", flush=True)
    return "manual"


def second_adjust(source: Path, config: Path, skus, dry_run: bool,
                  force: bool, workers: int = 2):
    from app.config import load_config

    cfg = load_config(str(config))
    count = {"ok": 0, "manual": 0, "skip": 0, "note": 0}
    jobs = []
    for sku_dir in sorted(source.iterdir()):
        if not sku_dir.is_dir() or (skus and sku_dir.name not in skus):
            continue
        second = sku_dir / "AI成品" / "需二次调整"
        if not second.is_dir():
            continue
        notes = []
        for path in sorted(second.iterdir()):
            if not path.is_file() or path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
                continue
            if MANUAL_MARK in path.name:
                continue
            parsed = parse_second(path.name)
            if parsed is None or not parsed[1]:
                notes.append(path.name)
                count["note"] += 1
                continue
            jobs.append((sku_dir, path, parsed[1]))
        if notes and not dry_run:
            notes_path = second / "备注.txt"
            existing = set(notes_path.read_text(encoding="utf-8").splitlines()) \
                if notes_path.is_file() else set()
            with notes_path.open("a", encoding="utf-8") as f:
                for name in notes:
                    line = f"{name}\t无具体动作，未处理"
                    if line not in existing:
                        f.write(line + "\n")
    if dry_run:
        for sku_dir, path, actions in jobs:
            stem = path.name.rsplit(".", 1)[0].split("_AI", 1)[0]
            print(f"[dry] {sku_dir.name}/{path.name} -> "
                  f"{stem}_AI_已处理_{'_'.join(actions)}.jpg actions={actions}")
        print(json.dumps({"second": count}, ensure_ascii=False))
        return
    states = []
    for sku_dir, path, actions in jobs:
        state = _second_job(sku_dir, path, actions, cfg, force)
        if state.get("status") == "skip":
            count["skip"] += 1
        else:
            states.append(state)

    def watermark_worker(job: dict) -> None:
        try:
            _run_second_watermark(job, config, cfg)
        except Exception as exc:  # noqa: BLE001
            job["ok"] = False
            job["info"]["error"] = str(exc)

    if states:
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            futures = [pool.submit(watermark_worker, job) for job in states]
            for future in as_completed(futures):
                future.result()
        _run_second_swaps(states, config)
        for job in states:
            try:
                count[_finish_second_job(job)] += 1
            except Exception as exc:  # noqa: BLE001
                print(f"second worker error: {exc}", flush=True)
                count["manual"] += 1
    print(json.dumps({"second": count}, ensure_ascii=False))


def _js_string(value) -> str:
    """生成纯 ASCII 的 JS 字符串字面量，避免 ExtendScript 按本地编码解析中文路径。"""
    return json.dumps(str(value), ensure_ascii=True)


def _psd_job(jsx_path: Path, params: dict, work: Path) -> Path:
    params_path = (work / "params.json").resolve()
    _write_json(params_path, params)
    jsx = jsx_path.read_text(encoding="utf-8").replace(
        'readJson($.getenv("PSD_PARAMS"))', f"readJson({_js_string(params_path)})"
    )
    job = (work / "job.jsx").resolve()
    # JSX 必须保持纯 ASCII；有人往模板里加中文时在这里立即报错，而不是等 Photoshop 8800。
    job.write_text(jsx, encoding="ascii")
    return job


def _cache_meta(template: Path, **extra) -> dict:
    return {
        "template": str(template),
        "mtime_ns": template.stat().st_mtime_ns,
        **extra,
    }


def _cache_meta_ok(meta_path: Path, template: Path, **extra) -> dict | None:
    if not meta_path.is_file():
        return None
    try:
        data = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return None
        if data.get("template") != str(template):
            return None
        if data.get("mtime_ns") != template.stat().st_mtime_ns:
            return None
        for key, value in extra.items():
            if data.get(key) != value:
                return None
        return data
    except (OSError, ValueError):
        return None


def ensure_bg(ratio: str, force: bool = False) -> tuple[Path, tuple[int, int, int, int]]:
    template_name = RATIOS[ratio]
    template = RATIO_PSD_ROOT / template_name
    bg_dir = WORK_ROOT / "psd_bg"
    out = bg_dir / f"{ratio}.png"
    meta_path = out.with_suffix(".json")
    if out.is_file() and not force:
        meta = _cache_meta_ok(meta_path, template)
        if meta:
            rect = meta.get("rect")
            if isinstance(rect, list) and len(rect) == 4:
                return out, tuple(int(v) for v in rect)
    bg_dir.mkdir(parents=True, exist_ok=True)
    work = WORK_ROOT / "psd_job" / ratio
    work.mkdir(parents=True, exist_ok=True)
    job = _psd_job(ROOT / "scripts" / "psd_bg.jsx", {
        "template": str(template), "layer": "1 (1)",
        "out": str(out.resolve()),
    }, work)
    proc = _run(["osascript", "-e",
                 f'tell application "Adobe Photoshop 2025" to do javascript file POSIX file "{job}"'])
    if proc.returncode != 0 or not out.is_file():
        raise RuntimeError(f"PSD background export failed: {proc.stderr}")
    match = re.search(r"OK:(-?\d+),(-?\d+),(\d+),(\d+)", proc.stdout or "")
    if not match:
        raise RuntimeError(f"PSD layer bounds export failed: {proc.stdout} {proc.stderr}")
    rect = tuple(int(match.group(i)) for i in range(1, 5))
    _write_json(meta_path, _cache_meta(template, rect=list(rect)))
    return out, rect


def _natural(text: str):
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", text)]


def confirmed_images(sku_dir: Path):
    return ordered_confirmed_images(sku_dir)


def _ink_mask(im: Image.Image, white: int = 245):
    r, g, b = im.convert("RGB").split()
    lut = [255 if v < white else 0 for v in range(256)]
    return ImageChops.lighter(
        ImageChops.lighter(r.point(lut), g.point(lut)), b.point(lut)
    )


def _edge_ink_counts(mask: Image.Image, columns: bool = False):
    m = mask.transpose(Image.TRANSPOSE) if columns else mask
    w, h = m.size
    data = m.tobytes()
    return [data.count(255, i * w, (i + 1) * w) for i in range(h)]


def trim_white_border(im: Image.Image, white: int = 245,
                      coverage: float = 0.99, max_frac: float = 0.12):
    """裁掉四周接近纯白的边；只用于成品/模特图。"""
    im = im.convert("RGB")
    mask = _ink_mask(im, white)
    w, h = mask.size
    if mask.getbbox() is None:  # 全白，保持原图
        return im
    rows = _edge_ink_counts(mask)
    flags = [c > (1.0 - coverage) * w for c in rows]
    if not any(flags):
        return im
    top = flags.index(True)
    bottom = h - flags[::-1].index(True)
    max_v = int(h * max_frac)
    top, bottom = min(top, max_v), max(bottom, h - max_v)
    if bottom - top < 0.5 * h:
        top, bottom = 0, h

    sub = mask.crop((0, top, w, bottom))
    cols = _edge_ink_counts(sub, columns=True)
    flags = [c > (1.0 - coverage) * (bottom - top) for c in cols]
    if not any(flags):
        left, right = 0, w
    else:
        left = flags.index(True)
        right = w - flags[::-1].index(True)
        max_h = int(w * max_frac)
        left, right = min(left, max_h), max(right, w - max_h)
        if right - left < 0.5 * w:
            left, right = 0, w
    if (top, bottom, left, right) == (0, h, 0, w):
        return im
    return im.crop((left, top, right, bottom))


def _fit_contain(im: Image.Image, size, max_upscale: float = 2.0):
    scale = min(size[0] / im.width, size[1] / im.height, max_upscale)
    if abs(scale - 1) > 0.001:
        im = im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))),
                       Image.LANCZOS)
    return im


def _stack_size_images(parts, gap: int = 12) -> Image.Image:
    """多张尺码图上下拼成一张，宽度取最大值，水平居中。"""
    width = max(im.width for im in parts)
    height = sum(im.height for im in parts) + gap * (len(parts) - 1)
    canvas = Image.new("RGB", (width, height), "white")
    y = 0
    for im in parts:
        canvas.paste(im, ((width - im.width) // 2, y))
        y += im.height + gap
    return canvas


def _size_chart_height(size, slot_width: int = SIZE_CHART_WIDTH,
                       min_height: int = SIZE_CHART_MIN_HEIGHT,
                       max_height: int = SIZE_CHART_MAX_HEIGHT) -> int:
    """多张尺码图按槽位宽度铺满时需要的画布高度。"""
    scale = min(slot_width / size[0], 2.0)  # 与 _fit_contain 的 max_upscale 一致
    return max(min_height, min(max_height, round(size[1] * scale)))


def _font_file() -> Path:
    for path in (
        Path("/Library/Fonts/AlibabaPuHuiTi-3-65-Medium.ttf"),
        Path.home() / "Library/Fonts/AlibabaPuHuiTi-3-65-Medium.ttf",
        Path("/Library/Fonts/AlibabaPuHuiTi-3-65-Medium.otf"),
    ):
        if path.is_file():
            return path
    raise FileNotFoundError("未找到阿里巴巴普惠体 65 Medium 字体文件")


def _wrap_text(text: str, font_path: Path, size: int, max_width: int) -> str:
    font = ImageFont.truetype(str(font_path), size)
    lines = []
    for para in str(text).splitlines():
        para = para.strip()
        if not para:
            continue
        line = ""
        for ch in para:
            trial = line + ch
            if line and font.getlength(trial) > max_width:
                lines.append(line)
                line = ch
            else:
                line = trial
        if line:
            lines.append(line)
    return "\n".join(lines)


def _fit_junjun_copy(text: str, max_width: int = 880, max_height: int = 1217,
                     start_size: int = 50, min_size: int = 30):
    """把 B2 文案排进君君“品牌理念”文字框，返回 (换行文本, 字号)。"""
    font_path = _font_file()
    paras = [p.strip() for p in str(text).splitlines() if p.strip()]
    for size in range(start_size, min_size - 1, -1):
        font = ImageFont.truetype(str(font_path), size)
        if paras and all(font.getlength(p) <= max_width for p in paras):
            if len(paras) * size * 1.45 <= max_height:
                return "\n".join(paras), size
    return _wrap_text(text, font_path, min_size, max_width), min_size


def _render_junjun_info(text: str, out: Path, width: int = 1460, height: int = 853) -> Path:
    """把 B3 产品信息文字渲染成图片，贴进“颜色信息/面料信息”。"""
    font_path = _font_file()
    size = 46
    wrapped = _wrap_text(text, font_path, size, width - 140)
    lines = wrapped.splitlines() or [""]
    while size > 28 and len(lines) * size * 1.7 > height - 120:
        size -= 2
        wrapped = _wrap_text(text, font_path, size, width - 140)
        lines = wrapped.splitlines() or [""]
    font = ImageFont.truetype(str(font_path), size)
    im = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(im)
    line_h = round(size * 1.7)
    total_h = line_h * len(lines)
    y = max(60, (height - total_h) // 2)
    for line in lines:
        draw.text((70, y), line, font=font, fill=(25, 25, 25))
        y += line_h
    out.parent.mkdir(parents=True, exist_ok=True)
    im.save(out, format="JPEG", quality=95)
    return out


def _prune_ratio_variants(out_dir: Path, chosen: dict, sku: str, ratio: str):
    if not out_dir.is_dir():
        return
    for p in out_dir.glob("*.jpg"):
        stem = p.name.split("_AI", 1)[0]
        if stem not in chosen or p.stem != Path(chosen[stem]).stem:
            dst_dir = WORK_ROOT / "ratio_obsolete" / sku / ratio
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst = dst_dir / p.name
            if dst.exists():
                dst = dst_dir / f"{p.stem}_{datetime.now():%H%M%S}{p.suffix}"
            shutil.move(str(p), str(dst))


def ratios(source: Path, skus, dry_run: bool, force: bool):
    bgs = {}
    for sku_dir in sorted(source.iterdir()):
        if not sku_dir.is_dir() or (skus and sku_dir.name not in skus):
            continue
        images = confirmed_images(sku_dir)
        if not images:
            continue
        chosen = {p.name.split("_AI", 1)[0]: p.name for p in images}
        if not dry_run:
            for ratio in RATIOS:
                _prune_ratio_variants(
                    sku_dir / "AI成品" / "确认图" / ratio, chosen, sku_dir.name, ratio
                )
        for src in images:
            base = None
            for ratio in RATIOS:
                out_dir = sku_dir / "AI成品" / "确认图" / ratio
                out = out_dir / f"{src.stem}.jpg"
                if out.is_file() and not force:
                    continue
                if dry_run:
                    print(f"[dry] {sku_dir.name}/{src.name} -> {ratio}/{out.name}")
                    continue
                if base is None:
                    with Image.open(src) as im:
                        base = trim_white_border(im.convert("RGB"))
                if not bgs:
                    bgs = {r: ensure_bg(r, force) for r in RATIOS}
                out_dir.mkdir(parents=True, exist_ok=True)
                bg_path, rect = bgs[ratio]
                bg = Image.open(bg_path).convert("RGB")
                canvas = ImageOps.fit(base, (rect[2], rect[3]), method=Image.LANCZOS)
                bg.paste(canvas, (rect[0], rect[1]))
                tmp = out.with_suffix(".jpg.part")
                bg.save(tmp, format="JPEG", quality=92)
                os.replace(tmp, out)
        print(f"{sku_dir.name}: ratios {len(images)} images")


def _images_in(root: Path, recursive: bool = False, min_long: int = 0):
    if not root.is_dir():
        return []
    source = root.rglob("*") if recursive else root.glob("*")
    paths = [
        p for p in source
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png")
    ]
    if min_long:
        usable = []
        for p in paths:
            try:
                with Image.open(p) as im:
                    if max(im.size) >= min_long:
                        usable.append(p)
            except Exception:
                pass
        paths = usable
    return sorted(paths, key=lambda p: _natural(str(p.relative_to(root))))


def _cover_canvas(src: Path, rect, trim: bool = True):
    _, _, w, h = rect
    with Image.open(src) as im:
        rgb = im.convert("RGB")
    if trim:
        rgb = trim_white_border(rgb)
    return ImageOps.fit(rgb, (w, h), method=Image.LANCZOS)


def _contain_canvas(src: Path, rect, fill=(255, 255, 255)):
    _, _, w, h = rect
    im = _fit_contain(Image.open(src).convert("RGB"), (w, h))
    canvas = Image.new("RGB", (w, h), fill)
    canvas.paste(im, ((w - im.width) // 2, (h - im.height) // 2))
    return canvas


def _cover_paste(bg: Image.Image, src: Path, rect):
    x, y, _, _ = rect
    bg.paste(_cover_canvas(src, rect), (x, y))


def _contain_paste(bg: Image.Image, src: Path, rect, fill=(255, 255, 255)):
    x, y, _, _ = rect
    bg.paste(_contain_canvas(src, rect, fill), (x, y))


def ensure_detail_bg(work_root: Path, force: bool = False, hide=None) -> Path:
    work = work_root / "detail"
    work.mkdir(parents=True, exist_ok=True)
    out = work / "detail_bg.jpg"
    meta_path = out.with_suffix(".json")
    hide_list = list(hide if hide is not None else DETAIL_HIDE)
    if out.is_file() and not force:
        if _cache_meta_ok(meta_path, DETAIL_TEMPLATE, hide=hide_list):
            return out
    job = _psd_job(ROOT / "scripts" / "psd_detail_bg.jsx", {
        "template": str(DETAIL_TEMPLATE),
        "hide": hide_list,
        "out": str(out.resolve()),
    }, work)
    proc = _run(["osascript", "-e",
                 f'tell application "Adobe Photoshop 2025" to do javascript file POSIX file "{job}"'])
    if proc.returncode != 0 or not out.is_file() or "MISSING" in proc.stdout:
        raise RuntimeError(f"detail background export failed: {proc.stdout} {proc.stderr}")
    _write_json(meta_path, _cache_meta(DETAIL_TEMPLATE, hide=hide_list))
    return out


def detail_cuts(nw: int, nd: int, nm: int):
    cuts = []
    if nw <= 0:
        cuts.append((WHITE_ROW_TOPS[0], WHITE_BOTTOM))
    else:
        rows = math.ceil(nw / 2)
        if rows < 3:
            cuts.append((WHITE_ROW_TOPS[rows], WHITE_BOTTOM))
    if nd <= 0:
        cuts.append((DETAIL_TOPS[0], MODEL_LABEL_TOP))
    elif nd == 1:
        cuts.append((DETAIL_TOPS[1], DETAIL_BOTTOM))
    elif nd == 2:
        cuts.append((DETAIL_TOPS[2], DETAIL_BOTTOM))
    if nm < len(MODEL_TOPS):
        cuts.append((MODEL_TOPS[nm] if nm > 0 else MODEL_TOPS[0], MODEL_BOTTOM))
    return cuts


def shift_y(y: int, cuts, extend_y: int = 0, extend_dy: int = 0) -> int:
    extra = extend_dy if extend_y and y > extend_y else 0
    return y + extra - sum(b - a for a, b in cuts if b <= y)


def _insert_white_rows(im: Image.Image, y: int, count: int) -> Image.Image:
    if count <= 0:
        return im
    w, h = im.size
    out = Image.new("RGB", (w, h + count), "white")
    out.paste(im.crop((0, 0, w, y)), (0, 0))
    out.paste(im.crop((0, y, w, h)), (0, y + count))
    return out


def remove_vertical_ranges(im: Image.Image, cuts):
    if not cuts:
        return im
    w, h = im.size
    pieces = []
    last = 0
    for a, b in sorted(cuts):
        if a > last:
            pieces.append(im.crop((0, last, w, a)))
        last = max(last, b)
    if last < h:
        pieces.append(im.crop((0, last, w, h)))
    out = Image.new("RGB", (w, sum(p.height for p in pieces)))
    top = 0
    for p in pieces:
        out.paste(p, (0, top))
        top += p.height
    return out


def run_detail_layers(work: Path, out_psd: Path, items, moves, crop_height: int,
                      texts=None, extend=None, hide=None, out_jpg: Path | None = None) -> None:
    job = _psd_job(ROOT / "scripts" / "psd_detail_layers.jsx", {
        "template": str(DETAIL_TEMPLATE),
        "hide": list(hide if hide is not None else DETAIL_HIDE),
        "out_psd": str(out_psd.resolve()),
        "out_jpg": str(out_jpg.resolve()) if out_jpg else "",
        "items": items,
        "moves": moves,
        "texts": texts or [],
        "crop_height": crop_height,
        "extend": extend or {},
    }, work)
    proc = _run(["osascript", "-e",
                 f'tell application "Adobe Photoshop 2025" to do javascript file POSIX file "{job}"'],
                timeout=1800)
    if proc.returncode != 0 or not out_psd.is_file() or "ERRORS" in proc.stdout:
        raise RuntimeError(f"detail PSD failed: {proc.stdout} {proc.stderr}")


def _detail_suffix(height: int) -> str:
    return ".psb" if height > 30000 else ".psd"


def _remove_other_detail_psd(out_psd: Path) -> None:
    other = out_psd.with_suffix(".psd" if out_psd.suffix.lower() == ".psb" else ".psb")
    if other.is_file():
        try:
            other.unlink()
        except OSError:
            pass


def _write_detail_sidecar(out_jpg: Path, template: Path, crop_height: int,
                          cuts, extend_y: int = 0, extend_dy: int = 0) -> None:
    width, _ = psd_slices.read_psd_canvas(template)
    bounds = psd_slices.map_slice_bounds(
        template, cuts, extend_y, extend_dy, crop_height
    )
    if not bounds:
        raise RuntimeError(f"无法根据模板生成切片边界: {template}")
    psd_slices.write_slice_sidecar(out_jpg, template, width, crop_height, bounds)


def slice_detail_jpg(src: Path, out_dir: Path, bounds=None, count: int = 15) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as im:
        w, h = im.size
        if bounds is None:
            bounds = [
                (round(i * h / count), round((i + 1) * h / count))
                for i in range(count)
            ]
        else:
            cleaned = []
            for top, bottom in bounds:
                a, b = max(0, int(top)), min(h, int(bottom))
                if b > a:
                    cleaned.append((a, b))
            if cleaned and cleaned[-1][1] < h:
                cleaned[-1] = (cleaned[-1][0], h)
            bounds = cleaned
        for i, (top, bottom) in enumerate(bounds, 1):
            part = im.crop((0, top, w, bottom))
            out = out_dir / f"{i}.jpg"
            tmp = out.with_suffix(".jpg.part")
            part.save(tmp, format="JPEG", quality=95, subsampling=0)
            os.replace(tmp, out)
    keep = {f"{i}.jpg" for i in range(1, len(bounds) + 1)}
    for old in out_dir.glob("*.jpg"):
        if old.stem.isdigit() and old.name not in keep:
            try:
                old.unlink()
            except OSError:
                pass
    return len(bounds)


def slice_all(source: Path, skus, dry_run: bool, force: bool):
    for sku_dir in sorted(source.iterdir()):
        if not sku_dir.is_dir() or (skus and sku_dir.name not in skus):
            continue
        src = sku_dir / "AI成品" / "确认图" / "详情页" / f"{sku_dir.name}_详情页.jpg"
        if not src.is_file():
            continue
        out_dir = src.parent / "切片"
        bounds = psd_slices.read_slice_sidecar(src)
        if bounds:
            expected = len(bounds)
        else:
            print(f"{sku_dir.name}: 详情页缺少模板切片信息，按旧 15 等分处理", flush=True)
            expected = psd_slices.LEGACY_SLICE_COUNT
        slice_paths = [out_dir / f"{i}.jpg" for i in range(1, expected + 1)]
        if not force and all(p.is_file() for p in slice_paths):
            src_mtime = src.stat().st_mtime
            if not any(p.stat().st_mtime < src_mtime for p in slice_paths):
                continue
        if dry_run:
            print(f"[dry] {sku_dir.name}: {src.name} -> 切片/1.jpg..{expected}.jpg ({expected})")
            continue
        written = slice_detail_jpg(
            src, out_dir, bounds=bounds if bounds else None, count=expected
        )
        print(f"{sku_dir.name}: 切片 -> {out_dir} ({written})")


def _project_name(source: Path) -> str:
    # 新结构 source 是日期目录（名字通常带数字），项目名在上一层。
    return source.parent.name if re.search(r"\d", source.name) else source.name


def _find_detail_template(name: str):
    for candidate_name in dict.fromkeys((name, name.removesuffix("项目"))):
        if not candidate_name:
            continue
        for pattern in ("{}详情页(模板)", "{}详情页模版"):
            for ext in (".psd", ".psb"):
                candidate = PSD_ROOT / "详情页" / f"{pattern.format(candidate_name)}{ext}"
                if candidate.is_file():
                    return candidate
    return None


def _is_junjun_detail_template(template: Path, project: str = "") -> bool:
    return "君君" in template.stem or "君君" in project


def detail(source: Path, skus, dry_run: bool, force: bool,
           font: str = DEFAULT_FONT, project: str = ""):
    global DETAIL_TEMPLATE
    inferred = _project_name(source)
    if DETAIL_TEMPLATE_OVERRIDE is None:
        template = _find_detail_template(project) if project else None
        if template is None:
            template = _find_detail_template(inferred)
        if template:
            DETAIL_TEMPLATE = template
        else:
            print(f"提示: 未找到项目详情页模板，使用 {DETAIL_TEMPLATE}", flush=True)
    if _is_junjun_detail_template(DETAIL_TEMPLATE, project or inferred):
        return detail_junjun(source, skus, dry_run, force, font)
    work_root = WORK_ROOT
    bg_path = None if dry_run else ensure_detail_bg(work_root, force)
    for sku_dir in sorted(source.iterdir()):
        if not sku_dir.is_dir() or (skus and sku_dir.name not in skus):
            continue
        images = confirmed_images(sku_dir)
        if not images:
            continue
        clothes = sku_dir / "衣服图"
        info = read_detail_info(clothes / "详情页信息.xlsx")
        whites = _images_in(clothes / "上装" / "白底图", min_long=400) + \
            _images_in(clothes / "下装" / "白底图", min_long=400)
        details = _images_in(clothes / "上装" / "细节", True, min_long=400) + \
            _images_in(clothes / "下装" / "细节", True, min_long=400)
        charts = _images_in(clothes / "尺码表", min_long=400)
        chart_height = SIZE_CHART_MIN_HEIGHT
        if info.size_images:
            charts = []
            if len(info.size_images) == 1:
                data, ext = info.size_images[0]
                path = work_root / sku_dir.name / "detail_layers" / f"尺码图_xlsx.{ext}"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                charts = [path]
                with Image.open(io.BytesIO(data)) as im:
                    chart_height = _size_chart_height(im.size)
            else:
                # 多张尺寸图上下拼成一张；槽位按内容加高，避免文字被压小
                size_parts = []
                for data, _ in info.size_images:
                    with Image.open(io.BytesIO(data)) as im:
                        size_parts.append(im.convert("RGB"))
                canvas = _stack_size_images(size_parts)
                chart_height = _size_chart_height(canvas.size)
                path = work_root / sku_dir.name / "detail_layers" / "尺码图_xlsx_combined.jpg"
                path.parent.mkdir(parents=True, exist_ok=True)
                canvas.save(path, format="JPEG", quality=95)
                charts = [path]
        chart_rect = (SIZE_CHART_RECT[0], SIZE_CHART_RECT[1],
                      SIZE_CHART_WIDTH, chart_height)
        extend_delta = chart_height - SIZE_CHART_MIN_HEIGHT
        texts = []
        if info.copy_text:
            texts.append({"name": "文案", "group": "文案", "text": info.copy_text, "font": font})
        if info.info_text:
            for line in info.info_text.splitlines():
                line = line.strip()
                if not line:
                    continue
                match = re.match(r"【\s*([^】]+?)\s*】", line)
                if match:
                    texts.append({"prefix": f"【 {match.group(1)} 】", "text": line, "font": font})
                else:
                    info.warnings.append(f"产品信息行无法识别: {line[:40]}")
        for warning in info.warnings:
            print(f"{sku_dir.name}: 提示 {warning}", flush=True)
        out = sku_dir / "AI成品" / "确认图" / "详情页" / f"{sku_dir.name}_详情页.jpg"
        models = images[1:11]
        used_whites = whites[:6]
        used_details = details[:4]
        cuts = detail_cuts(len(used_whites), len(used_details), len(models))
        crop_height = DETAIL_CANVAS_HEIGHT + extend_delta - sum(b - a for a, b in cuts)
        suffix = _detail_suffix(crop_height)
        out_psd = out.with_suffix(suffix)
        existing_bounds = psd_slices.read_slice_sidecar(out)
        has_sidecar = bool(existing_bounds and existing_bounds[-1][1] == crop_height)
        if (out.is_file() and out_psd.is_file() and has_sidecar and not force
                and not needs_detail_rebuild(sku_dir, out)):
            continue
        if dry_run:
            print(f"[dry] {sku_dir.name}: 首屏={images[0].name} 模特={len(models)} "
                  f"白底={len(whites)} 细节={len(details)} 尺码图={len(charts)} "
                  f"尺码高={chart_height}"
                  f"{f'(+{extend_delta})' if extend_delta else ''} "
                  f"文案={'有' if info.copy_text else '无'} 信息行={len(texts) - (1 if info.copy_text else 0)} "
                  f"输出={suffix}")
            continue
        bg = remove_vertical_ranges(Image.open(bg_path).convert("RGB"), cuts)
        bg = _insert_white_rows(bg, SIZE_CHART_BOTTOM, extend_delta)
        layer_dir = work_root / sku_dir.name / "detail_layers"
        layer_dir.mkdir(parents=True, exist_ok=True)
        items = []

        def add_layer(name: str, src: Path, rect, mode: str):
            x, y, w, h = rect
            new_rect = (x, shift_y(y, cuts, SIZE_CHART_BOTTOM, extend_delta), w, h)
            canvas = _cover_canvas(src, new_rect, trim=True) if mode == "cover" \
                else _contain_canvas(src, new_rect)
            path = layer_dir / f"{name}.jpg"
            canvas.save(path, format="JPEG", quality=95)
            bg.paste(canvas, (new_rect[0], new_rect[1]))
            items.append({
                "name": name, "group": DETAIL_GROUPS[name],
                "image": str(path.resolve()),
                "x": new_rect[0], "y": new_rect[1], "w": new_rect[2], "h": new_rect[3],
            })

        add_layer("首屏1", images[0], DETAIL_SLOTS["首屏1"], "cover")
        for i, src in enumerate(models, 1):
            add_layer(f"模特{i}", src, DETAIL_SLOTS[f"模特{i}"], "cover")
        for i, src in enumerate(used_whites, 1):
            rect = DETAIL_SLOTS[f"白底{i}"]
            if i == len(used_whites) and len(used_whites) % 2 == 1:
                row = (i + 1) // 2 - 1
                rect = (88 + (1275 - 621) // 2, WHITE_ROW_TOPS[row], 621,
                        DETAIL_SLOTS[f"白底{i}"][3])
            add_layer(f"白底{i}", src, rect, "contain")
        for i, src in enumerate(used_details, 1):
            rect = DETAIL_SLOTS[f"细节{i}"]
            if i == 3 and len(used_details) == 3:
                rect = (99 + (1241 - 477) // 2, DETAIL_TOPS[2], 477, 478)
            add_layer(f"细节{i}", src, rect, "contain")
        if charts:
            add_layer("尺码图", charts[0], chart_rect, "contain")

        moves = []
        for name, y in (("退货流程", 30813), ("洗护指南", 28661),
                        ("Model", 8135), ("模特展示", 8136),
                        ("矩形 5 拷贝 2", 8135)):
            dy = y - shift_y(y, cuts)
            if dy:
                moves.append({"name": name, "dy": dy})
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".jpg.part")
        bg.save(tmp, format="JPEG", quality=92)
        os.replace(tmp, out)
        run_detail_layers(
            work_root / sku_dir.name, out_psd, items, moves, crop_height,
            texts=texts,
            extend={"y": SIZE_CHART_BOTTOM, "dy": extend_delta} if extend_delta else None,
            out_jpg=out,
        )
        _remove_other_detail_psd(out_psd)
        _write_detail_sidecar(
            out, DETAIL_TEMPLATE, crop_height, cuts, SIZE_CHART_BOTTOM, extend_delta
        )
        print(f"{sku_dir.name}: detail -> {out} + {out_psd.name}")


def detail_junjun(source: Path, skus, dry_run: bool, force: bool,
                  font: str = DEFAULT_FONT):
    """君君 PSB：首屏 + 15 个模特槽、品牌理念文案、买家须知；细节/尺码不显示。"""
    work_root = WORK_ROOT
    bg_path = None if dry_run else ensure_detail_bg(work_root, force, hide=JUNJUN_HIDE_ALL)
    for sku_dir in sorted(source.iterdir()):
        if not sku_dir.is_dir() or (skus and sku_dir.name not in skus):
            continue
        images = confirmed_images(sku_dir)
        if not images:
            continue
        clothes = sku_dir / "衣服图"
        info = read_detail_info(clothes / "详情页信息.xlsx")

        model_imgs = images[1:15]
        model_used = len(model_imgs)
        copy_size = 0
        copy_lines = 0
        if info.copy_text.strip():
            wrapped, copy_size = _fit_junjun_copy(
                info.copy_text, max_width=1040, start_size=44)
            copy_lines = max(1, wrapped.count("\n") + 1)

        cuts = []
        if model_used < 14:
            cuts.append((JUNJUN_MODEL_TOPS[model_used], JUNJUN_MODEL_BOTTOM))
        if copy_size:
            # 产品文案只占文字框上半部分；把文案后的空白收掉。
            text_bottom = JUNJUN_COPY_TOP + copy_lines * copy_size * 1.8
            brand_cut_start = round(text_bottom + 40)
            if brand_cut_start < JUNJUN_BRAND_BOTTOM:
                cuts.append((brand_cut_start, JUNJUN_BRAND_BOTTOM))

        hide = [f"模特展示{i}" for i in range(model_used + 2, 16)]
        hide += ["细节展示", "尺码参考", "颜色信息/面料信息"]

        crop_height = JUNJUN_CANVAS_HEIGHT - sum(b - a for a, b in cuts)
        suffix = _detail_suffix(crop_height)
        out = sku_dir / "AI成品" / "确认图" / "详情页" / f"{sku_dir.name}_详情页.jpg"
        out_psd = out.with_suffix(suffix)
        existing_bounds = psd_slices.read_slice_sidecar(out)
        has_sidecar = bool(existing_bounds and existing_bounds[-1][1] == crop_height)
        if (out.is_file() and out_psd.is_file() and has_sidecar and not force
                and not needs_detail_rebuild(sku_dir, out)):
            continue

        if dry_run:
            print(f"[dry] {sku_dir.name}: 首屏=1 模特={model_used} "
                  f"砍高={sum(b - a for a, b in cuts)} 输出={suffix}")
            continue

        bg = remove_vertical_ranges(Image.open(bg_path).convert("RGB"), cuts)
        layer_dir = work_root / sku_dir.name / "detail_layers"
        layer_dir.mkdir(parents=True, exist_ok=True)
        items = []

        def add(name: str, group: str, src: Path, rect, mode: str = "contain"):
            x, y, w, h = rect
            new_rect = (x, shift_y(y, cuts), w, h)
            canvas = _cover_canvas(src, new_rect, trim=True) if mode == "cover" \
                else _contain_canvas(src, new_rect)
            path = layer_dir / f"{name.strip().replace('/', '_')}.jpg"
            canvas.save(path, format="JPEG", quality=95)
            bg.paste(canvas, (new_rect[0], new_rect[1]))
            items.append({
                "name": name, "group": group,
                "image": str(path.resolve()),
                "x": new_rect[0], "y": new_rect[1], "w": new_rect[2], "h": new_rect[3],
            })

        add("模特展示1", "模特展示", images[0], (0, 0, 1500, 2000), "cover")
        for n, src in enumerate(model_imgs, 2):
            top = JUNJUN_MODEL_TOPS[n - 2]
            add(f"模特展示{n}", "模特展示", src, (0, top, 1500, 2001), "cover")

        texts = []
        if copy_size:
            texts.append({
                "group": "品牌理念", "text": info.copy_text, "font": font, "size": copy_size,
                "box": [230, JUNJUN_COPY_TOP, 1040, 1217], "justify": "center",
            })

        moves = []
        for name, y in (("MODEL SHOW / 模特展示", JUNJUN_MODEL_LABEL_TOP),
                        ("买家须知", JUNJUN_BUYER_TOP)):
            dy = y - shift_y(y, cuts)
            if dy:
                moves.append({"name": name, "dy": dy})

        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = out.with_suffix(".jpg.part")
        bg.save(tmp, format="JPEG", quality=92)
        os.replace(tmp, out)
        run_detail_layers(
            work_root / sku_dir.name, out_psd, items, moves, crop_height,
            texts=texts,
            hide=hide,
            out_jpg=out,
        )
        _remove_other_detail_psd(out_psd)
        _write_detail_sidecar(out, DETAIL_TEMPLATE, crop_height, cuts)
        print(f"{sku_dir.name}: detail -> {out} + {out_psd.name}")


def main() -> int:
    global DETAIL_TEMPLATE, DETAIL_TEMPLATE_OVERRIDE, WORK_ROOT
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--config", default="", help="换衣/去水印阶段需要；详情页/比例阶段不需要")
    parser.add_argument("--skus", default="all")
    parser.add_argument("--stage",
                        choices=("watermark-audit", "second", "ratios", "detail", "slice", "finish", "all"),
                        default="all")
    parser.add_argument("--include-review", action="store_true",
                        help="水印审计也检查 AI成品/人工审核/")
    parser.add_argument("--detail-template", default="",
                        help="覆盖详情页 PSD；默认按项目名从 固定资料库/详情页/ 查找")
    parser.add_argument("--project", default="",
                        help="项目名；详情页模板默认从 source 路径推断")
    parser.add_argument("--font", default=DEFAULT_FONT,
                        help="详情页文字 PostScript 字体名；默认 AlibabaPuHuiTi_3_65_Medium")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    load_env()
    if args.detail_template:
        DETAIL_TEMPLATE = Path(args.detail_template).expanduser().resolve()
        DETAIL_TEMPLATE_OVERRIDE = DETAIL_TEMPLATE
    source = Path(args.source)
    project_name = args.project or _project_name(source)
    WORK_ROOT = Path("run") / "confirm_work" / (project_name or "default")
    skus = None if args.skus.strip().lower() == "all" else {s.strip() for s in args.skus.split(",")}
    if args.stage in ("watermark-audit", "all"):
        if not args.config:
            parser.error("--stage watermark-audit/all 需要 --config")
        cfg = load_config(args.config)
        db.init_db(cfg)
        conn = db.connect(cfg)
        try:
            summary = audit_project(
                conn, cfg, source, skus,
                include_review=args.include_review,
                dry_run=args.dry_run, force=args.force,
            )
        finally:
            conn.close()
        print(json.dumps(summary, ensure_ascii=False))
    if args.stage in ("second", "all"):
        if not args.config:
            parser.error("--stage second/all 需要 --config")
        second_adjust(source, Path(args.config), skus, args.dry_run, args.force, args.workers)
    if args.stage in ("ratios", "all"):
        ratios(source, skus, args.dry_run, args.force)
    if args.stage in ("detail", "all"):
        detail(source, skus, args.dry_run, args.force, args.font, args.project)
    if args.stage in ("slice", "all"):
        slice_all(source, skus, args.dry_run, args.force)
    if args.stage == "finish":
        print("[finish] ratios", flush=True)
        ratios(source, skus, args.dry_run, args.force)
        print("[finish] detail", flush=True)
        detail(source, skus, args.dry_run, args.force, args.font, args.project)
        print("[finish] slices", flush=True)
        slice_all(source, skus, args.dry_run, args.force)
        print("[finish] done", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
