#!/usr/bin/env python3
"""把 refresh_faces.py 的结果写回 DB / NAS / 君君 已换脸，并生成三格对比图。

- 12.8 / 周粥：备份 state.db + NAS 旧文件，更新 final_path/status/qc，调用
  publish_project.py 覆盖 _AI，再生成 _对比.jpg。
- 君君：pass 写 已换脸/，manual 写 已换脸_人工审核/；对比图只写本地。
用 .venv-face/bin/python 运行（需要 PIL）。
"""
from __future__ import annotations

import argparse
import io
import json
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import db  # noqa: E402
from app.config import load_config  # noqa: E402
from app.util import atomic_write, now_iso  # noqa: E402

SUCCESS = "成功对比图"
REVIEW = "人工审核"
PASS_STATES = {"pass", "skip_face"}
MANUAL_STATES = {"manual", "qc_unknown"}
REVIEW_STATES = MANUAL_STATES


def _font(size: int = 20):
    for name, index in (
        ("/System/Library/Fonts/Hiragino Sans GB.ttc", 2),
        ("/System/Library/Fonts/STHeiti Light.ttc", 0),
        ("/Library/Fonts/Arial Unicode.ttf", 0),
    ):
        path = Path(name)
        if path.exists():
            try:
                return ImageFont.truetype(str(path), size, index=index)
            except OSError:
                continue
    return ImageFont.load_default()


def make_sheet(out: Path, images: list[str], label: str, height: int = 800) -> bool:
    imgs = []
    for raw in images:
        path = Path(raw)
        if not path.is_file():
            continue
        im = Image.open(path).convert("RGB")
        im = im.resize(
            (max(1, int(im.width * height / im.height)), height),
            Image.LANCZOS,
        )
        imgs.append(im)
    if not imgs:
        return False
    gap, label_h = 12, 34
    width = sum(im.width for im in imgs) + gap * (len(imgs) - 1)
    row = Image.new("RGB", (width, height + label_h), (255, 255, 255))
    x = 0
    for im in imgs:
        row.paste(im, (x, label_h))
        x += im.width + gap
    ImageDraw.Draw(row).text((8, 6), label, font=_font(), fill=(20, 20, 20))
    buf = io.BytesIO()
    row.save(buf, format="JPEG", quality=92)
    atomic_write(out, buf.getvalue())
    return True


def _category(status: str) -> str:
    return SUCCESS if status in PASS_STATES else REVIEW


def _ai_name(stem: str, final: Path) -> str:
    return f"{stem}_AI{final.suffix}"


def _backup_nas(source: Path, sku: str, stem: str, backup_root: Path) -> int:
    count = 0
    for category in (SUCCESS, REVIEW):
        folder = source / sku / "AI成品" / category
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            if not path.is_file():
                continue
            if path.name.startswith(f"{stem}_AI") or path.name.startswith(f"{stem}_对比"):
                target = backup_root / category / path.name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, target)
                count += 1
    return count


def _backup_db(cfg, run_dir: Path) -> Path:
    target = run_dir / f"state.db.bak_pre_face_refresh_{datetime.now():%Y%m%d_%H%M%S}"
    src = sqlite3.connect(str(cfg.db_path))
    dst = sqlite3.connect(str(target))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    return target


def _load_summary(run_dir: Path, ids: set[int] | None) -> list[dict]:
    path = run_dir / "summary.json"
    if not path.is_file():
        raise SystemExit(f"找不到 {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    entries = data.get("entries") or data.get("results") or []
    normalized = []
    for raw in entries:
        entry = dict(raw)
        if "task_id" not in entry and "id" in entry:
            entry["task_id"] = int(entry["id"])
        if "output" not in entry and entry.get("final"):
            entry["output"] = entry["final"]
        if "status" not in entry:
            entry["status"] = "manual"
        normalized.append(entry)
    if ids is not None:
        normalized = [e for e in normalized if e.get("task_id") in ids]
    return normalized


def apply_db(args, cfg, entries: list[dict]) -> int:
    source = Path(args.source).expanduser().resolve()
    if not source.is_dir():
        raise SystemExit(f"源目录不存在: {source}")
    usable = [
        e for e in entries
        if e.get("status") in PASS_STATES | REVIEW_STATES
        and e.get("output") and Path(e["output"]).is_file()
    ]
    if not usable:
        print("没有可写回的 pass/manual 结果")
        return 0
    if args.dry_run:
        for e in usable[:10]:
            print(e["task_id"], e["status"], e.get("output"), "->", _category(e["status"]))
        print(f"dry-run: {len(usable)} tasks")
        return 0

    if any(not e.get("model_path") or not e.get("sku") for e in usable):
        conn = db.connect(cfg)
        try:
            for e in usable:
                if e.get("model_path") and e.get("sku"):
                    continue
                row = conn.execute(
                    "SELECT model_path, sku FROM tasks WHERE id=?",
                    (int(e["task_id"]),),
                ).fetchone()
                if row:
                    e["model_path"] = row["model_path"]
                    e["sku"] = row["sku"]
        finally:
            conn.close()

    run_dir = Path(args.run_dir)
    backup = _backup_db(cfg, run_dir)
    print(f"DB backup: {backup}")
    backup_nas = run_dir / "backup_nas" / source.name
    backed = 0
    for e in usable:
        stem = Path(e.get("model_path") or e["source"]).stem
        backed += _backup_nas(source, e["sku"], stem, backup_nas)
    print(f"NAS backup: {backed} files -> {backup_nas}")

    conn = db.connect(cfg)
    targets: dict[int, Path] = {}
    try:
        for e in usable:
            tid = int(e["task_id"])
            final = Path(e["output"])
            status = "DONE" if e["status"] in PASS_STATES else "NEEDS_REVIEW"
            overall = "pass" if e["status"] in PASS_STATES else (
                "uncertain" if e["status"] == "qc_unknown" else "manual"
            )
            stem = Path(e.get("model_path") or e["source"]).stem
            target = source / e["sku"] / "AI成品" / _category(e["status"]) / _ai_name(stem, final)
            targets[tid] = target
            qc_json = json.dumps({
                "face_refresh": True,
                "skip_face": e["status"] == "skip_face",
                "face_identity": {"verdict": "pass" if status == "DONE" else "manual"},
                "face_qc": e.get("qc") or {},
                "metrics": e.get("metrics") or {},
                "reference": e.get("reference"),
            }, ensure_ascii=False)
            conn.execute(
                """UPDATE tasks
                   SET final_path=?, status=?, qc_overall=?, qc_json=?,
                       published_path=?, updated_at=?
                   WHERE id=?""",
                (str(final), status, overall, qc_json, str(target),
                 now_iso(), tid),
            )
        conn.commit()
    finally:
        conn.close()

    if not args.no_publish:
        ids = ",".join(str(e["task_id"]) for e in usable)
        cmd = [
            sys.executable, str(ROOT / "scripts" / "publish_project.py"),
            "--config", args.config, "--source", str(source),
            "--ids", ids, "--force",
        ]
        print("publish:", " ".join(cmd))
        subprocess.run(cmd, check=True)

        conn = db.connect(cfg)
        try:
            for e in usable:
                tid = int(e["task_id"])
                if targets[tid].is_file():
                    conn.execute(
                        "UPDATE tasks SET published_path=? WHERE id=?",
                        (str(targets[tid]), tid),
                    )
            conn.commit()
        finally:
            conn.close()

        sheets = 0
        for e in usable:
            final = Path(e["output"])
            stem = Path(e.get("model_path") or e["source"]).stem
            out = source / e["sku"] / "AI成品" / _category(e["status"]) / f"{stem}_对比.jpg"
            label = f"task {e['task_id']}  |  模特原图  |  新成品  |  参考脸"
            if make_sheet(out, [e.get("model_path") or e["source"], str(final),
                                e.get("reference") or ""], label):
                sheets += 1
        print(f"sheets: {sheets}")
    return len(usable)


def apply_junjun(args, entries: list[dict]) -> int:
    source = Path(args.source).expanduser().resolve()
    run_dir = Path(args.run_dir)
    backup_root = run_dir / "backup"
    usable = [
        e for e in entries
        if e.get("status") in PASS_STATES | MANUAL_STATES
        and e.get("output") and Path(e["output"]).is_file()
    ]
    if not usable:
        print("没有可写回的 pass/manual 结果")
        return 0
    if args.dry_run:
        for e in usable[:10]:
            print(e["sku"], e["status"], e.get("publish_name"), "->", e["status"])
        print(f"dry-run: {len(usable)} images")
        return 0

    for folder in ("已换脸", "已换脸_人工审核"):
        (backup_root / folder).mkdir(parents=True, exist_ok=True)
    copied = 0
    for e in usable:
        sku = e["sku"]
        name = e.get("publish_name") or Path(e["output"]).name
        source_dir = source / sku / "待换脸图"
        pass_dir = source / sku / "已换脸"
        manual_dir = source / sku / "已换脸_人工审核"
        pass_dir.mkdir(parents=True, exist_ok=True)
        manual_dir.mkdir(parents=True, exist_ok=True)
        target_dir = pass_dir if e["status"] in PASS_STATES else manual_dir
        other_dir = manual_dir if target_dir == pass_dir else pass_dir

        for existing in (pass_dir / name, manual_dir / name):
            if existing.is_file():
                rel = existing.parent.name
                dst = backup_root / rel / sku / name
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(existing, dst)

        atomic_write(target_dir / name, Path(e["output"]).read_bytes())
        stale = other_dir / name
        if stale.is_file():
            stale.unlink()

        sheet = run_dir / "sheets" / sku / f"{Path(name).stem}_对比.jpg"
        label = f"{sku}  |  待换脸图  |  新成品  |  参考脸"
        make_sheet(sheet, [e["source"], e["output"], e.get("reference") or ""], label)
        copied += 1
    print(f"junjun: {copied} images -> {source}")
    print(f"backup: {backup_root}")
    return copied


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--project", required=True,
                        choices=("12.8", "12.9", "zhouzhou", "junjun"))
    parser.add_argument("--config", required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--run-dir", default="")
    parser.add_argument("--ids", default="")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-publish", action="store_true")
    args = parser.parse_args()

    cfg = load_config(args.config)
    run_dir = Path(args.run_dir) if args.run_dir else cfg.run_dir.parent / "face_refresh" / args.project
    args.run_dir = str(run_dir)
    ids = {int(x) for x in args.ids.split(",") if x.strip()} if args.ids.strip() else None
    entries = _load_summary(run_dir, ids)

    if args.project == "junjun":
        count = apply_junjun(args, entries)
    else:
        count = apply_db(args, cfg, entries)
    return 0 if count else 1


if __name__ == "__main__":
    raise SystemExit(main())
