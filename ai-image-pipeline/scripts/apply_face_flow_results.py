#!/usr/bin/env python3
"""把正面生成脸 A/B/C 试点结果写回任务表并发布到真实 NAS。

- 扫描所有 pilot/batch 产物，挑选每个任务最好的一张（C > B > A）。
- 只处理按用户标准 clean 的结果：脸通过 + 非姿势项无 fail。
- 姿势 fail 记为 manual_pass；全部 pass 记为 pass。
- 更新 final_path/qc_json/qc_overall/prompt_json，重建对比图，再复制到 NAS。
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db
from app.config import load_config
from app.deliver import deliver_task
from app.face_gen import clean_pass, face_passed, failed_items, synth_face_ok
from app.util import atomic_write, now_iso

RUNS = [
    ("pilot", Path("run/project_12.8/pilot_front_only")),
    ("pilot10", Path("run/project_12.8/pilot_front_only_10")),
    ("retry", Path("run/project_12.8/pilot_front_only_retry")),
    ("postswap", Path("run/project_12.8/pilot_front_only_postswap")),
    ("batch30", Path("run/project_12.8/front_only_batch30")),
    ("batch23", Path("run/project_12.8/front_only_batch23")),
    ("batch16", Path("run/project_12.8/front_only_batch16")),
    ("repair", Path("run/project_12.8/face_flow_repair")),
]
# (variant, image, qc, priority)
CANDIDATES = [
    ("C", "post_swap.png", "variantC_qc.json", 3),
    ("C_post", "task45_post_swap.jpg", "variantA_qc.json", 3),
    ("B", "variantB.png", "variantB_qc.json", 2),
    ("B_retry", "variantB_retry.png", "variantB_qc.json", 2),
    ("A", "variantA.png", "variantA_qc.json", 1),
]
ROUND1 = Path("run/project_12.8/pilot_face_gen/artifacts")
ROUND2 = Path("run/project_12.8/pilot_face_gen_round2/artifacts")


def _load(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _find_art(
    tid: int, names: tuple[str, ...], runs: list[tuple[str, Path]] | None = None,
) -> Path | None:
    runs = RUNS if runs is None else runs
    for _, root in runs:
        for name in names:
            path = root / "artifacts" / f"task_{tid}" / name
            if path.is_file():
                return path
    if runs is RUNS:
        for root in (ROUND2, ROUND1):
            for name in names:
                path = root / f"task_{tid}" / name
                if path.is_file():
                    return path
    return None


def collect(runs: list[tuple[str, Path]] | None = None) -> dict[int, dict]:
    runs = RUNS if runs is None else runs
    best: dict[int, dict] = {}
    for order, (run_name, root) in enumerate(runs):
        art = root / "artifacts"
        if not art.is_dir():
            continue
        for task_dir in art.glob("task_*"):
            try:
                tid = int(task_dir.name.split("_")[1])
            except (IndexError, ValueError):
                continue
            for variant, image_name, qc_name, priority in CANDIDATES:
                image = task_dir / image_name
                qc_path = task_dir / qc_name
                if not image.is_file() or not qc_path.is_file():
                    continue
                qc = _load(qc_path)
                if not clean_pass(qc):
                    continue
                score = (priority, order)
                current = best.get(tid)
                if current is None or score > current["score"]:
                    best[tid] = {
                        "id": tid,
                        "run": run_name,
                        "variant": variant,
                        "image": str(image.resolve()),
                        "qc": qc,
                        "score": score,
                    }

    # 45 的后换脸是单独写在根目录的，补进来；仅旧 12.8 全量扫描时启用
    if runs is RUNS:
        special = Path("run/project_12.8/pilot_front_only_postswap")
        image = special / "task45_post_swap.jpg"
        qc_path = special / "variantA_qc.json"
        if image.is_file() and qc_path.is_file():
            qc = _load(qc_path)
            if clean_pass(qc):
                best[45] = {
                    "id": 45, "run": "postswap", "variant": "C_post",
                    "image": str(image.resolve()), "qc": qc, "score": (4, 99),
                }
    return best


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", required=True)
    parser.add_argument("--source", required=True, help="真实项目根目录")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-publish", action="store_true")
    parser.add_argument("--run-dir", action="append", default=[])
    parser.add_argument("--ids", default="", help="逗号分隔任务 ID；为空则处理所有 clean 结果")
    args = parser.parse_args()

    cfg = load_config(args.config)
    source = Path(args.source).expanduser().resolve()
    if not source.is_dir():
        raise SystemExit(f"源目录不存在: {source}")
    wanted = {int(x) for x in args.ids.split(",") if x.strip()} or None
    runs = (
        [(f"run{i}", Path(p)) for i, p in enumerate(args.run_dir, start=1)]
        if args.run_dir else None
    )

    best = collect(runs)
    if wanted is not None:
        best = {tid: item for tid, item in best.items() if tid in wanted}
    if not best:
        print("没有可写回的 clean 结果")
        return 0

    conn = db.connect(cfg)
    backup: dict[int, dict] = {}
    applied: list[int] = []
    try:
        for tid in sorted(best):
            item = best[tid]
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            if not task:
                print(f"task {tid}: 不存在，跳过")
                continue
            backup[tid] = {
                "final_path": task["final_path"],
                "qc_overall": task["qc_overall"],
                "status": task["status"],
                "prompt_json": task["prompt_json"],
            }
            qc = item["qc"]
            all_pass = all(
                (v or {}).get("verdict") == "pass"
                for v in (qc.get("items") or {}).values()
            )
            overall = "pass" if all_pass else "manual_pass"
            prompts = json.loads(task["prompt_json"] or "{}")
            skip_face = bool(prompts.get("skip_face"))
            if skip_face:
                # 本项目的目标是换脸；完全遮挡的任务虽然出图 clean，也不进成功目录
                overall = "uncertain"
            next_status = "NEEDS_REVIEW" if skip_face else "DONE"
            face_used = _load(_find_art(tid, ("face_used.json",), runs) or Path("")) or {}
            face_source = face_used.get("mode") or ""
            if face_source == "real":
                used = Path(str(face_used.get("path") or ""))
                if used.is_file():
                    prompts["generation_face"] = str(used)
                    prompts["face_source"] = "real"
                    view = face_used.get("view") or "正面"
                    prompts["face_view"] = f"{view}（真实脸兜底）"
            elif face_source == "synthetic":
                used = Path(str(face_used.get("path") or ""))
                if used.is_file():
                    prompts["generation_face"] = str(used)
                    prompts["face_source"] = "synthetic"
            else:
                synth = _find_art(tid, ("synthetic_face_front.png", "synthetic_face.png"), runs)
                synth_qc = _load(_find_art(tid, ("synthetic_qc.json",), runs) or Path("")) or {}
                if synth and synth_face_ok(synth_qc):
                    prompts["generation_face"] = str(synth)
            desc = _find_art(tid, ("describe.json",), runs)
            if desc and prompts.get("face_source") != "real":
                d = _load(desc) or {}
                if d.get("head_angle"):
                    prompts["face_view"] = d["head_angle"]
            prompts["face_flow"] = item["variant"]
            prompts["face_flow_run"] = item["run"]
            note = (
                "人脸完全遮挡，未换脸；衣服已生成，转人工确认"
                if skip_face else
                ("人脸流程：正面生成脸 + A/B/C；姿势差异人工通过"
                 if overall == "manual_pass" else
                 "人脸流程：正面生成脸 + A/B/C")
            )
            if args.dry_run:
                print(
                    f"task {tid}: {item['variant']} -> {Path(item['image']).name} "
                    f"{overall} (原 {task['qc_overall']}/{task['status']})"
                )
                applied.append(tid)
                continue
            conn.execute(
                "UPDATE tasks SET final_path=?, qc_json=?, qc_overall=?, status=?, "
                "review_note=?, prompt_json=?, published_path=NULL, updated_at=? WHERE id=?",
                (
                    item["image"], json.dumps(qc, ensure_ascii=False), overall,
                    next_status, note, json.dumps(prompts, ensure_ascii=False),
                    now_iso(), tid,
                ),
            )
            conn.commit()
            task = conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
            result = deliver_task(cfg, conn, task, force=True, approved_by="face_flow")
            print(f"task {tid}: {item['variant']} {overall} -> {result.get('ai')}")
            applied.append(tid)
    finally:
        conn.close()

    if args.dry_run:
        print(f"dry-run clean={len(applied)} ids={applied}")
        return 0

    backup_path = Path(cfg.run_dir) / "backup" / (
        f"face_flow_{now_iso().replace(':','').replace('+','_')}.json"
    )
    atomic_write(backup_path, json.dumps(backup, ensure_ascii=False, indent=2).encode())
    print(f"backup -> {backup_path}")

    if applied and not args.no_publish:
        cmd = [
            sys.executable, "scripts/publish_project.py",
            "--config", args.config, "--source", str(source),
            "--ids", ",".join(map(str, applied)), "--force",
        ]
        print("publish:", " ".join(cmd))
        subprocess.run(cmd, check=False)
    print(f"applied={len(applied)} ids={applied}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
