#!/bin/zsh
# 正式流程：换衣批次 -> inswapper 只换脸 -> 8 项 QC
#
# 用法：
#   scripts/run_batch_with_inswapper.sh <config> <ids> <out-dir> [workers]
# 例：
#   scripts/run_batch_with_inswapper.sh run/project_12.8/config.json 12,16,18 run/project_12.8/batch_x 5
#
# 环境变量：
#   SKIP_BATCH=1  跳过换衣批次，只对已有 out-dir 跑 inswapper + QC
#   FORCE=1       重做已存在的 final
set -euo pipefail

if [ $# -lt 3 ]; then
  echo "usage: $0 <config> <ids> <out-dir> [workers]" >&2
  exit 2
fi
CONFIG="$1"
IDS="$2"
OUT="$3"
WORKERS="${4:-5}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

PY="${AI_PIPELINE_PYTHON:-$HOME/.venvs/ai-image-pipeline/bin/python}"
if [ ! -x "$PY" ]; then
  echo "缺少 Python 环境: $PY（需要 insightface/cv2）" >&2
  exit 2
fi

set -a
source "$HOME/.config/ai-image-pipeline/env"
set +a

if [ "${SKIP_BATCH:-0}" != "1" ]; then
  echo "== 1/2 换衣批次：$OUT"
  "$PY" scripts/run_front_only_batch.py \
    --config "$CONFIG" --ids "$IDS" --out-dir "$OUT" --workers "$WORKERS"
fi

FORCE_ARG=""
if [ "${FORCE:-0}" = "1" ]; then
  FORCE_ARG="--force"
fi

echo "== 2/2 inswapper + 8 项 QC"
"$PY" scripts/finalize_with_inswapper.py \
  --config "$CONFIG" --run-dir "$OUT" --ids "$IDS" \
  --out-dir "${OUT}_inswapper" --face-mode front $FORCE_ARG

echo "final -> ${OUT}_inswapper"
