#!/bin/bash
# ============================================================
# 启动本地 Chromium 并提供 CDP 端口 9222（供 agent connect_over_cdp 使用）
# ============================================================
set -e
cd "$(dirname "$0")/.."
PORT="${CDP_PORT:-9222}"

if curl -s --max-time 2 "http://127.0.0.1:${PORT}/json/version" >/dev/null 2>&1; then
  echo "✅ CDP 已在 127.0.0.1:${PORT} 运行"
  exit 0
fi

CHROME=""
for c in chromium chromium-browser google-chrome google-chrome-stable; do
  if command -v "$c" >/dev/null 2>&1; then CHROME="$c"; break; fi
done
if [ -z "$CHROME" ] && [ -x ".venv/bin/python" ]; then
  CHROME=$(.venv/bin/python - <<'PY'
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    print(p.chromium.executable_path)
PY
)
fi
if [ -z "$CHROME" ]; then
  echo "❌ 未找到 Chromium，请先运行 bash scripts/deploy_scnet.sh"; exit 1
fi

# 容器环境常带认证代理（http_proxy=user:pass@host:port），Chrome 不支持 URL 内认证，
# 这里起一个本地无认证中转，由 Python 侧补 Proxy-Authorization。
PROXY_ARG=()
LOCAL_PROXY_PORT="${LOCAL_PROXY_PORT:-18888}"
export LOCAL_PROXY_PORT
if [ -n "${http_proxy:-}" ] && printf '%s' "$http_proxy" | grep -q '@'; then
  if ! pgrep -f "scripts/proxy_auth.py" >/dev/null 2>&1; then
    echo "🔁 启动本地代理中转 127.0.0.1:${LOCAL_PROXY_PORT}"
    nohup python3 scripts/proxy_auth.py >/tmp/cua-local-proxy.log 2>&1 &
    sleep 1
  fi
  PROXY_ARG=(--proxy-server="http://127.0.0.1:${LOCAL_PROXY_PORT}")
fi

# 清理上次异常退出/实例重启后残留的 profile 锁（CDP 未运行才会走到这里）
PROFILE_DIR=/tmp/cua-chrome-profile
mkdir -p "$PROFILE_DIR"
rm -f "$PROFILE_DIR"/SingletonLock "$PROFILE_DIR"/SingletonCookie "$PROFILE_DIR"/SingletonSocket 2>/dev/null || true

echo "🚀 启动 Chromium: $CHROME (CDP 端口 $PORT)"
nohup "$CHROME" \
  --headless=new --no-sandbox --disable-dev-shm-usage --disable-gpu \
  --remote-debugging-address=127.0.0.1 --remote-debugging-port="${PORT}" \
  "${PROXY_ARG[@]}" \
  --user-data-dir="$PROFILE_DIR" about:blank >/tmp/cua-chrome.log 2>&1 &

for i in $(seq 1 30); do
  if curl -s --max-time 2 "http://127.0.0.1:${PORT}/json/version" >/dev/null 2>&1; then
    echo "✅ CDP 就绪: http://127.0.0.1:${PORT}"
    exit 0
  fi
  sleep 1
done
echo "❌ Chromium 启动超时，查看 /tmp/cua-chrome.log"; exit 1
