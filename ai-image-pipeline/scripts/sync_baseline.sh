#!/bin/zsh
# 项目任务开始前同步统一代码基线。
# 用法：
#   ./scripts/sync_baseline.sh
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

if [ -n "$(git status --porcelain)" ]; then
  echo "工作区有未提交改动，停止同步：" >&2
  git status --short >&2
  exit 2
fi

pipeline_pattern='run_front_only_batch\.py|finalize_with_inswapper\.py|prepare_tasks\.py|confirm_workflow\.py'

pipeline_pids_in_root() {
  local pid cmd cwd
  for pid in ${(f)"$(pgrep -f "$pipeline_pattern" 2>/dev/null || true)"}; do
    [ -n "$pid" ] || continue
    cmd="$(ps -p "$pid" -o command= 2>/dev/null || true)"
    if [[ "$cmd" == *"$ROOT"* ]]; then
      printf '%s\n' "$pid"
      continue
    fi
    cwd="$(lsof -a -p "$pid" -d cwd -Fn 2>/dev/null | sed -n 's/^n//p' | head -n 1)"
    if [[ -n "$cwd" && ( "$cwd" == "$ROOT" || "$cwd" == "$ROOT"/* ) ]]; then
      printf '%s\n' "$pid"
    fi
  done
}

if [ "${AI_SYNC_FETCH:-0}" = "1" ]; then
  git fetch --quiet origin refactor/unify-projects || true
fi

BASE_REF="${AI_BASELINE_REF:-refactor/unify-projects}"
if ! git rev-parse --verify "${BASE_REF}^{commit}" >/dev/null 2>&1; then
  BASE_REF="origin/refactor/unify-projects"
fi
if ! git rev-parse --verify "${BASE_REF}^{commit}" >/dev/null 2>&1; then
  echo "找不到基线 refactor/unify-projects；检查 git remote 或 AI_BASELINE_REF。" >&2
  exit 2
fi

TARGET="$(git rev-parse "${BASE_REF}^{commit}")"
CURRENT="$(git rev-parse HEAD)"
if [ "$CURRENT" != "$TARGET" ]; then
  pids=("${(@f)$(pipeline_pids_in_root)}")
  pids=(${pids:#})
  if (( ${#pids} > 0 )); then
    echo "当前 worktree 有流水线进程在跑（PID: ${(j:, :)pids}）；先暂停，再同步代码。" >&2
    exit 2
  fi
  echo "同步代码：${CURRENT:0:7} -> ${TARGET:0:7}"
  git switch --detach "$TARGET"
else
  echo "代码已是最新：${TARGET:0:7}"
fi

echo "当前提交："
git log -1 --oneline

echo "运行单元测试..."
./scripts/py.sh -m unittest discover -s tests
echo "同步完成。"
