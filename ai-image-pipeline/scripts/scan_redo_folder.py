#!/usr/bin/env python3
"""扫描 AI成品/需二次调整 中指定关键词的文件，匹配数据库任务。

默认只识别、不修改。加 --apply 才会把匹配到的任务改为 REDO_QUEUED
（resume_stage=generate），并把已识别的文件归档。

用法：
  ./scripts/py.sh scripts/scan_redo_folder.py \
    --source "/Volumes/.../君君项目" \
    --db run/projects/junjun/state.db \
    --keywords 衣长,长短,裤长,裙长
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path

from PIL import Image

DEFAULT_KEYWORDS = ("衣长", "长短", "裤长", "裙长")
DEFAULT_NOTE = (
    "衣长/下摆与平铺整体图不一致。请重新换衣：严格按整体图的衣长、"
    "下摆位置、腰线和版型，不要按模特身材推断；保持背景、姿势、人脸和配饰不变。"
)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def dhash(path: Path, n: int = 16) -> int:
    with Image.open(path) as im:
        im = im.convert("L").resize((n + 1, n))
        pixels = list(im.getdata())
    bits = 0
    for row in range(n):
        for col in range(n):
            bits = (bits << 1) | (pixels[row * (n + 1) + col] >
                                  pixels[row * (n + 1) + col + 1])
    return bits


def hamming(a: int, b: int) -> int:
    return bin(a ^ b).count("1")


def load_tasks(db: Path) -> dict[str, list[sqlite3.Row]]:
    conn = sqlite3.connect(db)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, sku, model_path, final_path, published_path, status, review_note "
            "FROM tasks ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    out: dict[str, list[sqlite3.Row]] = defaultdict(list)
    for row in rows:
        out[row["sku"]].append(row)
    return out


def _task_image(row: sqlite3.Row) -> Path | None:
    for field in ("final_path", "published_path"):
        raw = row[field]
        if raw and Path(raw).is_file():
            return Path(raw)
    return None


def match_file(path: Path, rows: list[sqlite3.Row], max_distance: int) -> dict:
    target_hash = sha256(path)
    target_dhash = None
    candidates = []
    for row in rows:
        image = _task_image(row)
        if image is None:
            continue
        try:
            if sha256(image) == target_hash:
                return {
                    "task_id": row["id"], "status": row["status"],
                    "method": "exact", "distance": 0,
                    "model_path": row["model_path"],
                    "task_image": str(image),
                }
        except OSError:
            continue
        if target_dhash is None:
            target_dhash = dhash(path)
        try:
            candidates.append((hamming(target_dhash, dhash(image)), row, image))
        except OSError:
            continue

    candidates.sort(key=lambda item: item[0])
    if not candidates:
        return {"method": "none", "task_id": None, "distance": None}
    distance, row, image = candidates[0]
    second = candidates[1][0] if len(candidates) > 1 else 999
    method = "dhash" if distance <= max_distance else "review"
    return {
        "task_id": row["id"],
        "status": row["status"],
        "method": method,
        "distance": distance,
        "second_distance": second,
        "model_path": row["model_path"],
        "task_image": str(image),
    }


def collect(source: Path, keywords, max_distance: int,
            manual: dict[str, int]) -> list[dict]:
    rows_by_sku = load_tasks(DB_PATH)
    found = []
    for path in sorted(source.rglob("AI成品/需二次调整/*")):
        if not path.is_file() or path.suffix.lower() not in (".jpg", ".jpeg", ".png"):
            continue
        if not any(word in path.name for word in keywords):
            continue
        rel = path.relative_to(source)
        rel_text = str(rel)
        parts = rel.parts
        sku = parts[1] if len(parts) > 3 else ""
        match = None
        if rel_text in manual:
            task_id = manual[rel_text]
            row = next((x for x in rows_by_sku.get(sku, []) if x["id"] == task_id), None)
            if row is not None:
                image = _task_image(row)
                match = {
                    "task_id": task_id,
                    "status": row["status"],
                    "method": "manual",
                    "distance": 0,
                    "model_path": row["model_path"],
                    "task_image": str(image) if image else "",
                }
        if match is None:
            match = match_file(path, rows_by_sku.get(sku, []), max_distance)
        found.append({
            "file": rel_text,
            "sku": sku,
            "match": match,
        })
    return found


def apply(found: list[dict], note: str) -> list[int]:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    now = datetime.now().astimezone().isoformat(timespec="seconds")
    applied: dict[int, list[Path]] = defaultdict(list)
    try:
        for item in found:
            match = item["match"]
            if match["method"] not in ("exact", "dhash", "manual"):
                continue
            task_id = match["task_id"]
            row = conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if row is None or row["status"] != "NEEDS_REVIEW":
                continue
            conn.execute(
                "UPDATE tasks SET status='REDO_QUEUED', resume_stage='generate', "
                "review_note=?, attempt=0, published_path=NULL, last_error=NULL, "
                "next_run_at=?, version=version+1 WHERE id=? AND status='NEEDS_REVIEW'",
                (note, now, task_id),
            )
            conn.execute(
                "INSERT INTO decisions(task_id, action, note, actor, from_status, to_status, created_at) "
                "VALUES(?, 'redo_with_note', ?, 'folder-scan', 'NEEDS_REVIEW', 'REDO_QUEUED', ?)",
                (task_id, note, now),
            )
            applied[task_id].append(SOURCE / item["file"])
        conn.commit()
    finally:
        conn.close()

    for task_id, paths in applied.items():
        for path in paths:
            archive = path.parent / "已识别重生成"
            archive.mkdir(parents=True, exist_ok=True)
            target = archive / path.name
            if target.exists():
                target = archive / f"{path.stem}_{datetime.now():%H%M%S}{path.suffix}"
            shutil.move(str(path), str(target))
    return sorted(applied)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", required=True)
    parser.add_argument("--db", required=True)
    parser.add_argument("--keywords", default=",".join(DEFAULT_KEYWORDS))
    parser.add_argument("--max-distance", type=int, default=16)
    parser.add_argument("--note", default=DEFAULT_NOTE)
    parser.add_argument("--manual", action="append", default=[],
                        help="人工指定 相对路径=任务ID，可重复")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--json-out", default="")
    args = parser.parse_args()

    global SOURCE, DB_PATH
    SOURCE = Path(args.source)
    DB_PATH = Path(args.db)
    keywords = tuple(x.strip() for x in args.keywords.split(",") if x.strip())
    manual = {}
    for item in args.manual:
        path, _, task_id = item.rpartition("=")
        if not path or not task_id.strip().isdigit():
            parser.error(f"--manual 需要 相对路径=任务ID: {item}")
        manual[path] = int(task_id)
    found = collect(SOURCE, keywords, args.max_distance, manual)

    high = [x for x in found
            if x["match"]["method"] in ("exact", "dhash", "manual")]
    review = [x for x in found
              if x["match"]["method"] not in ("exact", "dhash", "manual")]
    task_ids = sorted({x["match"]["task_id"] for x in high})
    summary = {
        "files": len(found),
        "matched_files": len(high),
        "matched_tasks": len(task_ids),
        "task_ids": task_ids,
        "review_files": [x["file"] for x in review],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    for item in found:
        m = item["match"]
        print(
            f"{item['file']} | task={m.get('task_id')} | {m.get('method')} "
            f"| d={m.get('distance')} | status={m.get('status')}"
        )
    if args.json_out:
        Path(args.json_out).write_text(
            json.dumps({"summary": summary, "files": found}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    if args.apply:
        applied = apply(found, args.note)
        print("applied_tasks=" + ",".join(str(x) for x in applied))
        if applied:
            print("next_ids=" + ",".join(str(x) for x in applied))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
