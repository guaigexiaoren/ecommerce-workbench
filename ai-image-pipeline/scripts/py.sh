#!/bin/zsh
# 固定 Python 环境：任何 worktree 都使用 ~/.venvs/ai-image-pipeline。
# 用法：
#   ./scripts/py.sh -m app project status --project langqing
#   ./scripts/py.sh scripts/confirm_workflow.py --help
set -e
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

if [ -f "$HOME/.config/ai-image-pipeline/env" ]; then
  set -a
  source "$HOME/.config/ai-image-pipeline/env"
  set +a
fi

PY="${AI_PIPELINE_PYTHON:-$HOME/.venvs/ai-image-pipeline/bin/python}"
if [ ! -x "$PY" ]; then
  echo "缺少 Python 环境: $PY" >&2
  exit 2
fi
exec "$PY" "$@"
