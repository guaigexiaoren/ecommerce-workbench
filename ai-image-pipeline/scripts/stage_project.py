#!/usr/bin/env python3
"""把 12.8 这种扁平项目 staging 成流水线布局。

源结构：
  <source>/{人脸图, <货号>/{模特图, 衣服图/{上装/{白底图,细节}, 下装/{白底图,细节}, 上身效果}}}

目标结构：
  <run>/staging/<project>/人脸图/
  <run>/staging/<project>/套装/<货号>/{模特图, 衣服图/{上装,下装}/...}
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.roles import DETAIL_ROLES
from app.util import is_ignored, list_images, natural_key

DEFAULT_SOURCE = Path("/Volumes/AI作图/内部项目/AI 项目/12.8/浪清待生成款式图")
DEFAULT_RUN = Path(__file__).resolve().parent.parent / "run" / "project_12.8"


ANGLE_PREFIX = (
    ("left30", "2_左30"),
    ("left45", "3_左45"),
    ("left60", "4_左60"),
    ("left90", "5_左90"),
    ("right30", "6_右30"),
    ("right45", "7_右45"),
    ("right60", "8_右60"),
    ("right90", "9_右90"),
)


def face_target_name(path: Path) -> str:
    stem = path.stem
    low = stem.lower()
    suffix = path.suffix.lower()
    for token, prefix in ANGLE_PREFIX:
        if token in low:
            return f"{prefix}_{stem}{suffix}"
    return f"1_正面_{stem}{suffix}"


def copy_image(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def discover_skus(source: Path) -> list[Path]:
    return sorted(
        [
            p for p in source.iterdir()
            if p.is_dir() and not is_ignored(p.name) and (p / "模特图").is_dir()
        ],
        key=lambda p: natural_key(p.name),
    )


def stage_clothing(sku_dir: Path, dst: Path) -> dict:
    counts = {"whole": 0, "detail": 0}
    for part in ("上装", "下装"):
        src_part = sku_dir / "衣服图" / part
        dst_part = dst / part

        for path in list_images(src_part / "白底图"):
            copy_image(path, dst_part / "整体" / path.name)
            counts["whole"] += 1

        detail_root = src_part / "细节"
        if detail_root.is_dir():
            roles = sorted(
                (p for p in detail_root.iterdir() if p.is_dir() and not is_ignored(p.name)),
                key=lambda p: natural_key(p.name),
            )
            for role_dir in roles:
                if role_dir.name not in DETAIL_ROLES:
                    raise SystemExit(f"未知细节目录: {role_dir}")
                for path in list_images(role_dir):
                    copy_image(path, dst_part / "细节" / role_dir.name / path.name)
                    counts["detail"] += 1
            for path in list_images(detail_root):
                copy_image(path, dst_part / "细节" / path.name)
                counts["detail"] += 1

    effect_dir = sku_dir / "衣服图" / "上身效果"
    for idx, path in enumerate(list_images(effect_dir), start=1):
        stem = path.stem
        for word in ("正面", "背面", "front", "back"):
            stem = stem.replace(word, "")
        stem = stem.strip("_- ") or "上身效果"
        name = f"上身效果_{idx}_{stem}{path.suffix.lower()}"
        copy_image(path, dst / "上装" / "整体" / name)
        counts["whole"] += 1

    return counts


def main() -> int:
    parser = argparse.ArgumentParser(description="把扁平项目 staging 成流水线布局")
    parser.add_argument("--source", type=Path, default=DEFAULT_SOURCE)
    parser.add_argument("--run", type=Path, default=DEFAULT_RUN)
    parser.add_argument("--project-name", default=None)
    parser.add_argument("--skus", default="all", help="all 或逗号分隔的货号")
    parser.add_argument("--min-whole", type=int, default=1)
    parser.add_argument("--min-detail", type=int, default=4)
    parser.add_argument("--min-clothing", type=int, default=7)
    parser.add_argument("--min-faces", type=int, default=4)
    parser.add_argument("--max-faces", type=int, default=12)
    parser.add_argument(
        "--front-only", action="store_true",
        help="只 stage 一张正面人脸（文件名不含 left/right/左/右/侧）",
    )
    parser.add_argument("--force", action="store_true", help="删除已有 staging 后重建")
    args = parser.parse_args()

    source = args.source.expanduser().resolve()
    run_dir = args.run.expanduser().resolve()
    project_name = args.project_name or source.name
    repo = Path(__file__).resolve().parent.parent
    run_root = (repo / "run").resolve()

    if not source.is_dir():
        raise SystemExit(f"源目录不存在: {source}")
    if not run_dir.is_relative_to(run_root):
        raise SystemExit(f"run 目录必须在 {run_root} 下: {run_dir}")
    if source.is_relative_to(run_dir) or run_dir.is_relative_to(source):
        raise SystemExit("源目录和 run 目录不能互相包含")

    faces = list_images(source / "人脸图")
    if args.front_only:
        fronts = [
            p for p in faces
            if not any(tok in p.stem.lower() for tok in ("left", "right", "左", "右", "侧"))
        ]
        if not fronts:
            raise SystemExit(f"没有人脸图文件名可识别为正面: {source / '人脸图'}")
        faces = fronts[:1]
    if not (args.min_faces <= len(faces) <= args.max_faces):
        raise SystemExit(
            f"人脸图应为 {args.min_faces}-{args.max_faces} 张，实际 {len(faces)}: "
            f"{source / '人脸图'}"
        )

    skus = discover_skus(source)
    if not skus:
        raise SystemExit(f"没有发现含 模特图/ 的货号: {source}")

    if args.skus.strip().lower() == "all":
        selected = skus
    else:
        wanted = {s.strip() for s in args.skus.split(",") if s.strip()}
        selected = [s for s in skus if s.name in wanted]
        missing = wanted - {s.name for s in selected}
        if missing:
            raise SystemExit(f"货号不存在: {sorted(missing)}")

    staging = run_dir / "staging"
    project = staging / project_name
    if staging.exists():
        if not args.force:
            raise SystemExit(
                f"staging 已存在: {staging}\n"
                "确认重来请加 --force，并同时清理 state.db / delivered / published / artifacts / cache"
            )
        shutil.rmtree(staging)
    project.mkdir(parents=True)

    for face in faces:
        copy_image(face, project / "人脸图" / face_target_name(face))

    total_models = 0
    for sku_dir in selected:
        sku = sku_dir.name
        models = list_images(sku_dir / "模特图")
        if not models:
            raise SystemExit(f"{sku}/模特图 为空")
        sku_dst = project / "套装" / sku
        for model in models:
            copy_image(model, sku_dst / "模特图" / model.name)
        counts = stage_clothing(sku_dir, sku_dst / "衣服图")
        total_models += len(models)
        print(f"  {sku}: models={len(models)} whole={counts['whole']} detail={counts['detail']}")
        if (
            counts["whole"] < args.min_whole
            or counts["detail"] < args.min_detail
            or counts["whole"] + counts["detail"] < args.min_clothing
        ):
            raise SystemExit(
                f"{sku} 衣服图不达标: {counts}; 要求 whole>={args.min_whole} "
                f"detail>={args.min_detail} total>={args.min_clothing}"
            )

    print(f"source:  {source}")
    print(f"project: {project}")
    print(f"skus:    {len(selected)}")
    print(f"faces:   {len(faces)}")
    print(f"tasks:   {total_models}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
