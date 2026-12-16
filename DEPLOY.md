# CUA Agent 部署说明（SCNet Jupyter）

部署位置：`/root/cua-agent`
运行环境：`.venv`（Python 3.11，继承容器系统包）
模型服务：OpenCode Go
- `api_base`: `https://opencode.ai/inference/go/openai/v1`
- `api_model`: `deepseek-v4.1-flash`
- `api_key`: 见 `config.json`（勿提交到公开仓库）

## 快速运行

```bash
cd /root/cua-agent

# 1) 试跑示例任务（自动起 Chromium + 本地代理）
bash scripts/run_local.sh data/example_tasks.json outputs

# 2) 跑自己的任务文件
bash scripts/run_local.sh /root/cua-agent/my_tasks.json outputs_mine
```

结果目录：`outputs/<task_idx>_<task_id>/`
- `result.json`（评分字段 `agent_answer`）
- `trajectory/*.png`
- `capture.json`

## 组件说明

- `scripts/deploy_scnet.sh`：安装依赖、Playwright Chromium、导入自检
- `scripts/start_browser.sh`：启动 headless Chromium（CDP 9222）
- `scripts/proxy_auth.py`：容器带认证代理时，给 Chrome 做本地无认证中转（127.0.0.1:18888）
- `scripts/run_local.sh`：激活 venv、起浏览器和执行 `scripts/run.sh`
- `scripts/run.sh`：官方评测入口（`task_file output_dir cdp_url...`）

评测时直接用官方入口（CDP URL 由评测系统提供）：

```bash
bash scripts/run.sh <task_file> <output_dir> <cdp_url1> [cdp_url2] ...
```

## 换模型

编辑 `config.json` 的 `api_model`，例如 `kimi-k3`、`glm-5.3`（需确认 Go 套餐包含）。
请求已带 `User-Agent: cua-agent/1.0` 与 `x-opencode-session`（`OPENCODE_SESSION` 可覆盖）。

## Web 控制台

- 入口：`https://c-2133094690118287362.dzai.scnet.cn:58043/`（自定义服务 8000）
- 启动：`bash /root/cua-agent/webui/start.sh`（启动 Chrome + uvicorn，已写入平台“服务启动指令”）
- 功能：网页提交任务、实时日志（SSE）、最新截图、最终答案；一次一个任务，其余排队
- 直接本地运行：`bash webui/start.sh`，然后访问 `http://127.0.0.1:8000/`
- exe 下载：`https://c-2133094690118287362.dzai.scnet.cn:58043/download/agent-client.exe`

### 本地 CodeAct 执行后端（默认）

网页提交的任务默认在 SCNet Notebook 容器内**本地执行**（`webui/local_agent.py`）：

- 沙箱：`webui_runs/<run_id>/sandbox`，提供 bash / 文件工具（`run_bash`、`list_files` 等）
- 浏览器：容器内 headless Chromium（CDP `127.0.0.1:9222`）的 `browser_*` 工具
- 执行方式：模型输出 ```python 代码块，在持久化 Python 会话中执行，`finished(answer)` 提交答案；
  兼容模型偶发的 DSML 工具标记（自动转为等价 Python 调用）
- 环境变量 `WEBUI_AGENT=legacy` 可回退到旧的 `scripts/run_local.sh`（WebRetriever 模板 agent）

## 已验证

- `.venv` 导入 `agent/web_controller` 通过
- Chrome 经本地代理可打开 https://example.com
- 端到端 smoke：`status: SUCCESS`，产出 `result.json`
