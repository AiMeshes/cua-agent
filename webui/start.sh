#!/bin/bash
# ============================================================
# 自定义服务启动入口：Chrome(CDP 9222) + Web 控制台(0.0.0.0:8000)
# ============================================================
set -e
cd "$(dirname "$0")/.."
PROJECT_DIR="$(pwd)"

# 平台执行启动指令时不一定继承容器代理环境，做一次兜底
if [ -z "${http_proxy:-}" ] && [ -f webui/proxy.env ]; then
  set -a
  # shellcheck disable=SC1091
  . webui/proxy.env
  set +a
fi

# 本地/部署的 Jev 决策模型密钥等环境变量（不入库）
if [ -f webui/jev.env ]; then
  set -a
  # shellcheck disable=SC1091
  . webui/jev.env
  set +a
fi

# 旧版 Jupyter 转发占用 8000 时先让位
pkill -f "scripts/port_forward.py" 2>/dev/null || true
# 平台重启/重复执行时，先结束旧的 web 进程，避免端口冲突
pkill -f "[u]vicorn webui.app" 2>/dev/null || true
sleep 1

# 启动（或复用）本地 Chromium
bash scripts/start_browser.sh || true

export PYTHONUNBUFFERED=1
exec "$PROJECT_DIR/.venv/bin/python" -m uvicorn webui.app:app \
  --host 0.0.0.0 --port 8000 --log-level info
