#!/bin/bash
# ============================================================
# SCNet Jupyter 容器内部署脚本（在项目根目录执行：bash scripts/deploy_scnet.sh）
# 作用：创建隔离 venv、安装依赖、安装 Playwright Chromium、做导入自检
# 模型配置已写在 config.json（OpenCode Go）
# ============================================================
set -e
cd "$(dirname "$0")/.."
PROJECT_DIR="$(pwd)"
echo "📁 项目目录: $PROJECT_DIR"

PY=""
for c in python3 python; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; assert sys.version_info>=(3,10)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  echo "❌ 未找到 Python 3.10+"; exit 1
fi
echo "🐍 使用 $($PY --version 2>&1)"

# 独立 venv（继承系统包，避免破坏容器里的 sglang/torch 环境）
if [ ! -x "$PROJECT_DIR/.venv/bin/python" ]; then
  echo "📦 创建 venv ..."
  "$PY" -m venv --system-site-packages "$PROJECT_DIR/.venv" || {
    echo "⚠️ venv 创建失败，回退到当前 Python 环境"
    "$PY" -m pip install -q playwright openai requests opencv-python-headless
    PLAY="$PY"
  }
fi
if [ -x "$PROJECT_DIR/.venv/bin/python" ]; then
  # shellcheck disable=SC1091
  . "$PROJECT_DIR/.venv/bin/activate"
  echo "📦 安装 Python 依赖 ..."
  python -m pip install -q --upgrade pip
  python -m pip install -q playwright openai requests opencv-python-headless
  PLAY="python"
fi

echo "🌐 安装 Playwright Chromium ..."
# 国内镜像优先，失败再走官方
PLAYWRIGHT_DOWNLOAD_HOST="${PLAYWRIGHT_DOWNLOAD_HOST:-https://cdn.npmmirror.com/binaries/playwright}" \
  "$PLAY" -m playwright install chromium || "$PLAY" -m playwright install chromium
echo "✅ 依赖安装完成"

echo "🔍 导入自检 ..."
"$PLAY" - <<'PYEOF'
import os, sys, json
sys.path.insert(0, os.path.join(os.getcwd(), "src", "agent"))
import agent, web_controller, prompts
cfg = json.load(open("config.json", encoding="utf-8"))
print("agent/web_controller 导入 OK")
print("model:", cfg["api_model"], "| base:", cfg["api_base"])
PYEOF

echo
echo "下一步："
echo "  1) 启动本地 Chromium（首次）：bash scripts/start_browser.sh"
echo "  2) 试跑示例任务：bash scripts/run_local.sh"
