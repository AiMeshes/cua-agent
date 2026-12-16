#!/bin/bash
# ============================================================
# 本地试跑：启动浏览器 + 用 OpenCode Go 模型跑任务
# 用法: bash scripts/run_local.sh [tasks.json] [output_dir]
# ============================================================
set -e
cd "$(dirname "$0")/.."
TASKS="${1:-data/example_tasks.json}"
OUT="${2:-outputs}"
# run.sh 会先 cd 到 src/agent，这里统一转成绝对路径
TASKS="$(cd "$(dirname "$TASKS")" && pwd)/$(basename "$TASKS")"
mkdir -p "$OUT"
OUT="$(cd "$OUT" && pwd)"

# 使用部署时创建的隔离 venv（scripts/run.sh 内部调用 python3）
if [ -x .venv/bin/python ]; then
  # shellcheck disable=SC1091
  . .venv/bin/activate
  echo "🐍 venv: $(python3 --version 2>&1)"
fi

bash scripts/start_browser.sh

# 一次运行内固定 session id，便于 OpenCode 做路由和 prompt cache
export OPENCODE_SESSION="${OPENCODE_SESSION:-ses_$(date +%s)_$RANDOM}"
echo "🔗 session: $OPENCODE_SESSION"

bash scripts/run.sh "$TASKS" "$OUT" "http://127.0.0.1:9222"
