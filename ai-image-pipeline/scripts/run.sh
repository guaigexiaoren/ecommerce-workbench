#!/bin/zsh
# 启动流水线（扫描 + 出图 + 审核台）。关闭终端即停止。
set -e
cd "$(dirname "$0")/.."

if [ -f "$HOME/.config/ai-image-pipeline/env" ]; then
  set -a
  source "$HOME/.config/ai-image-pipeline/env"
  set +a
fi

PYTHON="${AI_PIPELINE_PYTHON:-${PYTHON:-$HOME/.venvs/ai-image-pipeline/bin/python}}"
if [ ! -x "$PYTHON" ]; then
  echo "缺少 Python 环境: $PYTHON" >&2
  exit 2
fi
exec "$PYTHON" -m app serve "$@"
