"""项目级配置与统一编排。

一个项目一份描述文件（projects/<名字>.json），所有命令都通过
`python -m app project <action> --project <名字>` 进入，避免每个项目
各记一套脚本和参数。

描述文件示例见 `projects/example.json`。这里只做薄编排：真正的生成、
换脸、质检仍由现有脚本完成，后续再逐步把脚本能力收进 app/。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass, field, replace
from pathlib import Path

from . import db
from .config import PROJECT_ROOT, Config, _load_or_create_token, load_config
from .scanner import scan_once

PROJECTS_DIR = PROJECT_ROOT / "projects"
DEFAULT_RUN_PREFIX = PROJECT_ROOT / "run" / "projects"


def _resolve(path: str | os.PathLike, base: Path = PROJECT_ROOT) -> Path:
    p = Path(path).expanduser()
    return p if p.is_absolute() else (base / p)


@dataclass
class Project:
    name: str
    mode: str
    config_path: Path
    source: Path | None = None
    run_dir: Path | None = None
    review_port: int | None = None
    options: dict = field(default_factory=dict)
    descriptor: Path | None = None

    def config(self) -> Config:
        cfg = load_config(self.config_path)
        if self.run_dir:
            cfg = with_run_dir(cfg, self.run_dir)
            cfg = replace(cfg, review_token=_project_token(self.config_path, self.run_dir))
        if self.review_port is not None:
            cfg = replace(cfg, review_port=self.review_port)
        cfg.ensure_dirs()
        return cfg


def with_run_dir(cfg: Config, run_dir: str | os.PathLike) -> Config:
    """把引擎配置切到项目自己的 run 目录，保证 DB/台账/缓存不串。"""
    run_dir = _resolve(run_dir)
    run_dir.mkdir(parents=True, exist_ok=True)
    return replace(
        cfg,
        run_dir=run_dir,
        db_path=run_dir / "state.db",
        artifacts_dir=run_dir / "artifacts",
        cache_dir=run_dir / "cache" / "prepared",
        logs_dir=run_dir / "logs",
    )


def _project_token(config_path: Path, run_dir: Path) -> str:
    try:
        raw = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = {}
    explicit = str((raw.get("review") or {}).get("token") or "").strip()
    return explicit or _load_or_create_token(run_dir)


def load_env_file() -> None:
    """载入 API key 环境文件；只补缺失项，不打印值。"""
    path = Path.home() / ".config" / "ai-image-pipeline" / "env"
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if key and key.replace("_", "").isalnum() and key not in os.environ:
            os.environ[key] = value.strip().strip("'\"")


def load_project(name_or_path: str | os.PathLike) -> Project:
    raw = Path(name_or_path).expanduser()
    if raw.is_file() and raw.suffix.lower() == ".json":
        descriptor = raw.resolve()
    else:
        descriptor = PROJECTS_DIR / f"{name_or_path}.json"
        if not descriptor.is_file():
            # 兼容旧的 run/project_<名字>/config.json
            legacy = PROJECT_ROOT / "run" / f"project_{name_or_path}" / "config.json"
            if legacy.is_file():
                return Project(
                    name=str(name_or_path),
                    mode="generate",
                    config_path=legacy,
                    run_dir=legacy.parent,
                )
            raise FileNotFoundError(f"找不到项目配置: {descriptor}")

    data = json.loads(descriptor.read_text(encoding="utf-8"))
    name = str(data.get("name") or descriptor.stem)
    config_raw = data.get("config") or f"run/project_{name}/config.json"
    config_path = _resolve(config_raw)
    run_raw = data.get("run_dir") or (DEFAULT_RUN_PREFIX / name)
    source_raw = data.get("source")
    review = data.get("review") or {}
    port = review.get("port") if review.get("port") is not None else data.get("review_port")
    return Project(
        name=name,
        mode=str(data.get("mode") or "generate"),
        config_path=config_path,
        source=_resolve(source_raw) if source_raw else None,
        run_dir=_resolve(run_raw),
        review_port=int(port) if port is not None else None,
        options=data.get("options") or {},
        descriptor=descriptor,
    )


def list_projects() -> int:
    files = sorted(
        p for p in PROJECTS_DIR.glob("*.json")
        if not p.name.endswith(".config.json")
    )
    if not files:
        print(f"没有项目配置：{PROJECTS_DIR}")
        return 0
    print("名字\t模式\t源目录\t运行目录")
    for path in files:
        try:
            project = load_project(path)
        except Exception as exc:  # noqa: BLE001
            print(f"{path.stem}\t配置错误\t{exc}\t-")
            continue
        print(f"{project.name}\t{project.mode}\t{project.source or '-'}\t{project.run_dir}")
    return 0


def _script(name: str) -> str:
    return str(PROJECT_ROOT / "scripts" / name)


def _run(cmd: list, dry_run: bool = False) -> int:
    line = " ".join(str(x) for x in cmd)
    print("+ " + line, flush=True)
    if dry_run:
        return 0
    proc = subprocess.run([str(x) for x in cmd], cwd=str(PROJECT_ROOT))
    if proc.returncode != 0:
        print(f"命令失败，退出码 {proc.returncode}: {line}", file=sys.stderr)
    return proc.returncode


def face_python(project: Project) -> str:
    raw = str(project.options.get("face_python") or ".venv-face/bin/python")
    path = _resolve(raw)
    return str(path) if path.is_file() else sys.executable


def stage(project: Project, args) -> int:
    if project.mode != "generate":
        print(f"项目 {project.name} 模式是 {project.mode}，不需要 stage")
        return 2
    if not project.source:
        print("项目配置缺少 source")
        return 2
    opts = project.options.get("stage") or {}
    run_dir = project.run_dir or (DEFAULT_RUN_PREFIX / project.name)
    cmd = [
        sys.executable, _script("stage_project.py"),
        "--source", str(project.source),
        "--run", str(run_dir),
        "--project-name", str(opts.get("project_name") or project.source.name),
    ]
    if opts.get("front_only"):
        cmd.append("--front-only")
    for key, flag in (
        ("min_whole", "--min-whole"),
        ("min_detail", "--min-detail"),
        ("min_clothing", "--min-clothing"),
        ("min_faces", "--min-faces"),
        ("max_faces", "--max-faces"),
    ):
        if opts.get(key) is not None:
            cmd += [flag, str(opts[key])]
    if opts.get("skus"):
        cmd += ["--skus", str(opts["skus"])]
    if args.force:
        cmd.append("--force")
    return _run(cmd, args.dry_run)


def scan(project: Project, args) -> int:
    cfg = project.config()
    opts = project.options.get("scan") or {}
    projects = opts.get("projects") or project.options.get("scan_projects") or None
    skus = opts.get("skus") or project.options.get("scan_skus") or None
    dates = opts.get("dates") or project.options.get("scan_dates") or None
    db.init_db(cfg)
    conn = db.connect(cfg)
    try:
        summary = scan_once(cfg, conn, projects=projects, skus=skus, dates=dates)
    finally:
        conn.close()
    print(json.dumps(summary, ensure_ascii=False))
    return 0


def prepare(project: Project, args) -> int:
    if project.mode != "generate":
        print(f"项目 {project.name} 模式是 {project.mode}，不需要 prepare")
        return 2
    opts = project.options.get("prepare") or {}
    workers = args.workers or int(opts.get("workers") or 2)
    cmd = [
        sys.executable, _script("prepare_tasks.py"),
        "--config", str(project.config_path),
        "--workers", str(workers),
    ]
    if args.ids:
        cmd += ["--ids", str(args.ids)]
    else:
        cmd.append("--all-pending")
    if opts.get("ignore_swappable", True):
        cmd.append("--ignore-swappable")
    if args.force:
        cmd.append("--force")
    return _run(cmd, args.dry_run)


def generate(project: Project, args) -> int:
    if project.mode == "face_only":
        return face_only(project, args)
    if project.mode == "repair":
        return repair(project, args)

    opts = project.options.get("generate") or {}
    ids = args.ids or opts.get("ids")
    if not ids:
        print("generate 需要 --ids，例如 --ids 1,2,3（或写在项目配置 options.generate.ids）")
        return 2
    workers = args.workers or int(opts.get("workers") or 5)
    out_dir = _resolve(args.out_dir) if args.out_dir else (project.run_dir / "batch")
    cmd = [
        sys.executable, _script("run_front_only_batch.py"),
        "--config", str(project.config_path),
        "--ids", str(ids), "--workers", str(workers),
        "--out-dir", str(out_dir),
    ]
    if opts.get("face_defer", True):
        cmd.append("--face-defer")
    else:
        cmd.append("--no-face-defer")
    if opts.get("real_face_fallback"):
        cmd.append("--real-face-fallback")
    return _run(cmd, args.dry_run)


def finalize(project: Project, args) -> int:
    if project.mode != "generate":
        print(f"项目 {project.name} 模式是 {project.mode}，不需要 finalize")
        return 2
    opts = project.options.get("finalize") or {}
    batch = _resolve(args.out_dir) if args.out_dir else (project.run_dir / "batch")
    out_dir = project.run_dir / "batch_inswapper"
    cmd = [
        face_python(project), _script("finalize_with_inswapper.py"),
        "--config", str(project.config_path),
        "--run-dir", str(batch), "--out-dir", str(out_dir),
        "--face-mode", str(opts.get("face_mode") or "front"),
    ]
    if args.ids:
        cmd += ["--ids", str(args.ids)]
    if opts.get("sharpen"):
        cmd += ["--sharpen", str(opts["sharpen"])]
    if opts.get("no_qc"):
        cmd.append("--no-qc")
    if args.force:
        cmd.append("--force")
    return _run(cmd, args.dry_run)


def publish(project: Project, args) -> int:
    if project.mode == "face_only":
        print(f"项目 {project.name} 模式是 face_only，结果已直接写入已换脸目录")
        return 0
    if not project.source:
        print("项目配置缺少 source")
        return 2
    cfg = project.config()
    run_dir = (
        _resolve(args.run_dir) if getattr(args, "run_dir", None)
        else (project.run_dir / "batch_inswapper")
    )
    if cfg.layout == "project_date" and project.mode == "generate":
        from .finalize_publish import publish_finalized
        ids = {int(x) for x in str(args.ids).split(",") if x.strip()} if args.ids else None
        summary = publish_finalized(cfg, run_dir, ids=ids, dry_run=args.dry_run)
        print(json.dumps(summary, ensure_ascii=False))
        return 0 if not summary.get("failed") else 1

    opts = project.options.get("publish") or {}
    cmd = [
        sys.executable, _script("apply_face_refresh.py"),
        "--project", str(opts.get("apply_project") or project.name),
        "--config", str(project.config_path),
        "--source", str(project.source),
        "--run-dir", str(run_dir),
    ]
    if args.ids:
        cmd += ["--ids", str(args.ids)]
    if args.dry_run:
        cmd.append("--dry-run")
    if args.no_publish:
        cmd.append("--no-publish")
    return _run(cmd, args.dry_run)


def face_only(project: Project, args) -> int:
    if not project.source:
        print("项目配置缺少 source")
        return 2
    opts = project.options.get("face_only") or {}
    workers = args.workers or int(opts.get("workers") or 2)
    cmd = [
        face_python(project), _script("run_face_swap_only.py"),
        "--config", str(project.config_path),
        "--source", str(project.source),
        "--run-dir", str(project.run_dir / "face_swap_only"),
        "--workers", str(workers),
    ]
    if opts.get("out_name"):
        cmd += ["--out-name", str(opts["out_name"])]
    if args.force:
        cmd.append("--force")
    return _run(cmd, args.dry_run)


def repair(project: Project, args) -> int:
    if not project.source:
        print("项目配置缺少 source")
        return 2
    opts = project.options.get("repair") or {}
    out_dir = project.run_dir / "face_refresh" / project.name
    cmd = [
        face_python(project), _script("refresh_faces.py"),
        "--project", project.name,
        "--config", str(project.config_path),
        "--source", str(project.source),
        "--out-dir", str(out_dir),
        "--face-mode", str(opts.get("face_mode") or "front"),
    ]
    if args.ids:
        cmd += ["--ids", str(args.ids)]
    if args.force:
        cmd.append("--force")
    rc = _run(cmd, args.dry_run)
    if rc:
        return rc
    args.run_dir = str(out_dir)
    return publish(project, args)


def status(project: Project) -> int:
    try:
        cfg = project.config()
    except FileNotFoundError:
        print(f"配置不存在: {project.config_path}")
        print("先复制 config/config.example.json 到该路径，或把项目配置指向已有 config.json")
        return 2
    print(f"项目: {project.name}  模式: {project.mode}")
    print(f"源目录: {project.source or '-'}")
    print(f"配置: {project.config_path}")
    print(f"运行目录: {project.run_dir}")
    print(f"审核台: http://127.0.0.1:{cfg.review_port}/")
    if not cfg.db_path.is_file():
        print("数据库: 未初始化")
        return 0
    conn = db.connect(cfg)
    try:
        rows = conn.execute(
            "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status ORDER BY status"
        ).fetchall()
        print("任务: " + (", ".join(f"{r['status']}={r['n']}" for r in rows) or "(无)"))
        print(f"未解决告警: {len(db.open_alerts(conn))}")
    finally:
        conn.close()
    return 0


def run(project: Project, args) -> int:
    if project.mode != "generate":
        return generate(project, args)
    rc = generate(project, args)
    if rc:
        return rc
    rc = finalize(project, args)
    if rc:
        return rc
    return publish(project, args)


ACTIONS = {
    "stage": stage,
    "scan": scan,
    "prepare": prepare,
    "generate": generate,
    "finalize": finalize,
    "publish": publish,
    "run": run,
}


def cmd_project(args) -> int:
    if args.action == "list":
        return list_projects()
    if not args.project:
        print("需要 --project <名字>")
        return 2
    try:
        project = load_project(args.project)
    except FileNotFoundError as exc:
        print(exc)
        return 2
    load_env_file()
    if args.action == "status":
        return status(project)
    handler = ACTIONS.get(args.action)
    if handler is None:
        print(f"未知动作: {args.action}")
        return 2
    try:
        return handler(project, args)
    except FileNotFoundError as exc:
        print(f"配置不存在: {exc}")
        return 2
