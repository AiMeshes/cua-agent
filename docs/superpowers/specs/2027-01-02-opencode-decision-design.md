# OpenCode Go Gemini Decision 决策模型接入设计

日期：2027-01-02
分支：`feat/opencode-decision`（基于 `origin/main`）

## 背景与事实核对

给共享 Jev 决策层（`window/jev.py`、`webui/jev.py`，两份同源）增加 OpenCode Go 的 Gemini Decision 决策模型调用，供 Windows 客户端与 Web 控制台（`webui/local_agent.py`）使用。

用提供的 key 对 OpenCode Go 实测（2027-01-02）：

- OpenCode Go 模型列表里的决策模型是 `gemini-decision-1`（Gemini Decision 1）和 `gemini-decision-2`；没有 `gemini-decision-v1`，该 ID 在 chat 与 systemone 端点均返回 400 `Model gemini-decision-v1 isn't included in OpenCode Go`。本设计默认使用 `gemini-decision-1`。
- 决策模型走 System One API：`POST https://opencode.ai/inference/go/systemone/v1/systemone`，请求体 `{"model","state","questions":{"<id>":{"type":"noul|choice|score","instructions","criteria"?}}}`，与现有 `hosted` 协议（jevmodel.org / TypeSafe Jev）同构；官方文档说明 `gemini-decision-1` 与 Jev 使用同一 System One 请求。
- 所给 key 有效，但当前 5 小时 Go 额度已用满（`/v1/usage`: rolling rate-limited 100%，`resetsAt` 2027-01-02T12:00:41Z），实测请求返回 429 `GoUsageLimitError`。真实响应体待额度重置后再联调确认；实现沿用现有 hosted 的响应解析。

## 目标 / 非目标

目标：

- `JevClient` 新增 `opencode` 协议（别名 `opencode-go`、`go`、`systemone`）；默认 base `https://opencode.ai/inference/go/systemone`、默认 model `gemini-decision-1`；`jev_base_url` 含 `opencode.ai` 时自动识别为 `opencode`。
- 复用 System One 请求构造与响应解析（choice / noul / score），让 guard、screen、priority、`jev_decide`、`browser_jev_*` 现有能力全部适用。
- opencode 请求带 `x-opencode-session` 头（`OPENCODE_SESSION` 环境变量，缺省生成随机 `ses_` + hex）。
- 非 2xx 时解析 opencode 错误 JSON（`{"error":{"type","message"}}` 或 `{"type":"error","error":{...}}`），错误信息包含类型与 message（429 时保留重置提示）。
- 补充配置示例、README 文档和单元测试；真实 API key 不提交到仓库。

非目标：

- 不改 Mac 客户端（`mac/`）。
- 不支持图片/音频/视频/PDF 的 `state` 多模态输入（v1 只发文本；`jev_use_screenshot` 对 opencode 默认 false）。
- 不部署到 SCNet，不做真实 API 集成测试。

## 方案选择

- **A（选定）**：在 `JevClient` 中新增 `opencode` 协议，复用 hosted/System One 的请求与解析逻辑，并补默认值、自动识别、错误解析、会话头和测试。
- B：不改代码，仅将运行配置指向现有 `hosted` 协议（`jev_base_url=https://opencode.ai/inference/go/systemone`、`jev_model=gemini-decision-1`）。能通但缺默认值/自动识别/错误提示/测试覆盖。
- C：独立新客户端或走 chat/completions。`gemini-decision-1` 不是 chat 模型（实测 400），且会脱离现有 Jev 流程。

## 设计

1. `window/jev.py`（同步复制到 `webui/jev.py`，两份保持字节一致）：
   - 新增常量 `DEFAULT_OPENCODE_BASE = "https://opencode.ai/inference/go/systemone"`、`DEFAULT_OPENCODE_MODEL = "gemini-decision-1"`。
   - `__init__`：协议归一化，`opencode` / `opencode-go` / `go` / `systemone` → `opencode`；未指定时按 base 推断（含 `opencode.ai` → opencode，含 `jevmodel`/`typesafe` → hosted，否则 local）。opencode 协议使用对应默认 base 与默认 model（`jev_model` 显式配置优先）。`use_screenshot` 默认仅 `local` 为 true。
   - System One URL：base 已经以 `/v1/systemone` 结尾则原样使用，否则拼 `base + "/v1/systemone"`（兼容完整 URL）。
   - `_post`：opencode 协议附加 `x-opencode-session`；非 2xx 时尝试从 JSON 提取 `error.type`/`error.message`（或顶层 `type`），拼成可读 `RuntimeError`，解析失败回退现有 `HTTP {status} {text[:300]}`。
   - `decide()`：`hosted` 与 `opencode` 共用 System One 分支（原 `_decide_hosted` 逻辑，POST 到 System One URL）。
   - `status()`：`hosted`/`opencode` 返回 `self.model`。
2. 配置与密钥：
   - `window/config.example.json` 更新 jev 示例字段为 opencode 配置，`jev_api_key` 留空串（空串时环境变量 `JEV_API_KEY` 生效）；根目录 `config.json` 保持原占位符模板不变（已跟踪文件里的配置值会覆盖环境变量，真实配置走部署文件/环境变量）。
   - `window/README.md` 增加 `opencode` 协议说明与示例。
   - `webui/start.sh` 参照 `webui/proxy.env` 的兜底，source 未入库的 `webui/jev.env`（`JEV_API_KEY` 等）；`.gitignore` 忽略 `webui/jev.env`。真实 key 写入本地 `webui/jev.env` 以及仓库外部署快照 `remote/cua-agent/config.json`，不进入 git。
3. 测试 `tests/test_jev.py`：
   - 默认 base/model、协议别名与自动识别（纯构造，不发请求）。
   - 向 fake System One server 验证：URL 以 `/v1/systemone` 结尾、payload 结构、`Authorization` 与 `x-opencode-session` 头、choice/noul/score 解析、health_check。
   - 429 及嵌套错误 JSON 的报错文本解析。
4. 验证：`python -m unittest discover -s tests -v` 全绿；`python -m py_compile` 通过；`cmp window/jev.py webui/jev.py` 一致。

## 待办 / 风险

- 真实接口响应体未实测（429 额度限制），额度重置（2027-01-02T12:00:41Z）后需要用真实 key 调一次 `/v1/systemone` 确认解析无误。
