# OpenCode Go Gemini Decision Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 给共享 Jev 决策层（`JevClient`）新增 OpenCode Go 的 `opencode` 协议，用 System One 接口调用 `gemini-decision-1` 决策模型。

**Architecture:** 在 `window/jev.py`（并同步复制到 `webui/jev.py`）里新增 `opencode` 协议，复用现有 System One（原 `hosted`）请求构造与响应解析；补充默认 base/model、`opencode.ai` 自动识别、`x-opencode-session` 头、opencode 错误 JSON 格式化。配置走 `window/config.example.json`、README、`webui/jev.env`（未入库，`start.sh` 兜底 source），真实 key 不进入 git。

**Tech Stack:** Python 3 标准库（http.client / json / uuid / unittest），现有 `ThreadingHTTPServer` 假服务测试。

**Spec:** `docs/superpowers/specs/2027-01-02-opencode-decision-design.md`

## Global Constraints

- `window/jev.py` 与 `webui/jev.py` 必须字节一致（`cmp window/jev.py webui/jev.py` 通过）。
- 默认 base 为 `https://opencode.ai/inference/go/systemone`，默认 model 为 `gemini-decision-1`；`gemini-decision-v1` 是无效 ID。
- 真实 API key 不得进入任何 git 跟踪文件；仓库只放占位符或空串。真实 key 只写入未入库的 `webui/jev.env`（chmod 600）和仓库外 `~/cua-work/remote/cua-agent/config.json`。
- 不修改 `mac/` 目录；不新增第三方依赖。
- 单测命令：`python -m unittest tests.test_jev -v`；全量：`python -m unittest discover -s tests -v`。

## Review Focus

- `jev_base_url` 已经是完整的 `.../v1/systemone` 时，不能拼成 `/v1/systemone/v1/systemone`（Task 1）。
- `jev_protocol` 写成别名或大小写混写（`opencode-go`、`go`、`systemone`、`OpenCode`）都必须归一化为 `opencode`（Task 1）。
- 未设置 `OPENCODE_SESSION` 时必须生成 `ses_` + 32 位 hex，并在同一 client 的多次请求间复用（Task 1）。
- opencode 协议默认不发送截图（`use_screenshot=False`），避免把 local 协议的图片 state 发给 System One（Task 1）。
- 错误体为嵌套 `{"type":"error","error":{...}}`、`{"error":{...}}` 或纯文本时必须得到可读错误，不能抛解析异常（Task 2）。

---

### Task 1: opencode 协议、System One 地址与会话头

**Files:**
- Modify: `window/jev.py`（imports、常量、`JevClient.__init__`、`status`、`_post`、`decide`、`_decide_hosted`→`_decide_systemone`、新增 `_systemone_url`）
- Modify: `webui/jev.py`（复制 `window/jev.py`）
- Test: `tests/test_jev.py`

**Interfaces:**
- Consumes: 无（首个任务）。
- Produces: `JevClient.protocol ∈ {"local","hosted","opencode"}`；`JevClient.base: str`；`JevClient.model: str`；`JevClient.session: str`；`JevClient._systemone_url() -> str`；`JevClient._post(path_or_url: str, payload: dict) -> dict`（`path_or_url` 以 `http://`/`https://` 开头时按完整 URL 发送）。

- [ ] **Step 1: 写失败测试并更新假服务记录会话头**

在 `tests/test_jev.py` 的 `FakeJevHandler.do_POST` 里把请求记录改为包含 `x-opencode-session` 头：

```python
        type(self).requests.append(
            {
                "path": self.path,
                "auth": self.headers.get("Authorization"),
                "session": self.headers.get("x-opencode-session"),
                "body": body,
            }
        )
```

在 `JevClientTests` 里新增测试：

```python
    def test_opencode_protocol_defaults_and_aliases(self):
        c = JevClient({"jev_base_url": "https://opencode.ai/inference/go/systemone", "jev_api_key": "oc-test"})
        self.assertEqual(c.protocol, "opencode")
        self.assertEqual(c.base, "https://opencode.ai/inference/go/systemone")
        self.assertEqual(c.model, "gemini-decision-1")
        self.assertTrue(c.enabled)
        self.assertEqual(c.status()["model"], "gemini-decision-1")
        self.assertFalse(c.use_screenshot)
        for alias in ("opencode", "opencode-go", "go", "systemone", "OpenCode"):
            c2 = JevClient({"jev_protocol": alias, "jev_api_key": "oc-test"})
            self.assertEqual(c2.protocol, "opencode", alias)
            self.assertEqual(c2.base, "https://opencode.ai/inference/go/systemone", alias)
            self.assertEqual(c2.model, "gemini-decision-1", alias)

    def test_opencode_request_url_payload_and_session_header(self):
        old = os.environ.get("OPENCODE_SESSION")
        os.environ["OPENCODE_SESSION"] = "ses_test_fixed_123"
        try:
            c = JevClient(
                {
                    "jev_enabled": True,
                    "jev_protocol": "opencode",
                    "jev_base_url": self.base,
                    "jev_api_key": "oc-test-key",
                    "jev_timeout": 5,
                }
            )
            res = c.choice("which one?", ["alpha", "beta"], state="pick one")
            self.assertTrue(res["ok"])
            self.assertEqual(res["choice"], "alpha")
            req = FakeJevHandler.requests[-1]
            self.assertEqual(req["path"], "/v1/systemone")
            self.assertEqual(req["auth"], "Bearer oc-test-key")
            self.assertEqual(req["session"], "ses_test_fixed_123")
            self.assertEqual(req["body"]["model"], "gemini-decision-1")
            self.assertEqual(req["body"]["state"], "pick one")
            self.assertEqual(req["body"]["questions"]["q"]["type"], "choice")
            noul = c.noul("is it?", state="x")
            self.assertTrue(noul["ok"])
            self.assertAlmostEqual(noul["p_true"], 0.91, places=2)
            self.assertEqual(FakeJevHandler.requests[-1]["session"], "ses_test_fixed_123")
            sc = c.score("how much?", state="x")
            self.assertTrue(sc["ok"])
            self.assertAlmostEqual(sc["score"], 2.0, places=3)
            self.assertTrue(c.health_check())
        finally:
            if old is None:
                os.environ.pop("OPENCODE_SESSION", None)
            else:
                os.environ["OPENCODE_SESSION"] = old

    def test_opencode_generates_session_when_env_missing(self):
        old = os.environ.pop("OPENCODE_SESSION", None)
        try:
            c = JevClient(
                {
                    "jev_enabled": True,
                    "jev_protocol": "opencode",
                    "jev_base_url": self.base,
                    "jev_api_key": "k",
                    "jev_timeout": 5,
                }
            )
            self.assertRegex(c.session, r"^ses_[0-9a-f]{32}$")
            c.noul("q", state="s")
            c.noul("q", state="s")
            sessions = [r["session"] for r in FakeJevHandler.requests[-2:]]
            self.assertEqual(sessions[0], c.session)
            self.assertEqual(sessions[1], c.session)
        finally:
            if old is not None:
                os.environ["OPENCODE_SESSION"] = old

    def test_opencode_full_systemone_base_not_duplicated(self):
        c = JevClient(
            {
                "jev_enabled": True,
                "jev_protocol": "opencode",
                "jev_base_url": self.base + "/v1/systemone",
                "jev_api_key": "k",
                "jev_timeout": 5,
            }
        )
        self.assertEqual(c._systemone_url(), self.base + "/v1/systemone")
        self.assertTrue(c.noul("q", state="s")["ok"])
        self.assertEqual(FakeJevHandler.requests[-1]["path"], "/v1/systemone")
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -m unittest tests.test_jev.JevClientTests.test_opencode_protocol_defaults_and_aliases tests.test_jev.JevClientTests.test_opencode_request_url_payload_and_session_header -v`
Expected: FAIL（`protocol` 目前推断为 `local`、`model` 为 `jev-latest`、`session` 属性不存在）。

- [ ] **Step 3: 实现协议、URL 与会话头（`window/jev.py`）**

- 顶部 `import uuid`；新增常量：
  `DEFAULT_OPENCODE_BASE = "https://opencode.ai/inference/go/systemone"`、`DEFAULT_OPENCODE_MODEL = "gemini-decision-1"`。
- `__init__` 协议归一化：`protocol in ("opencode-go", "go", "systemone")` 映射为 `"opencode"`；协议为空时按 base 推断（`"opencode.ai" in base` → `"opencode"`；`"jevmodel" in base or "typesafe" in base` → `"hosted"`；否则 `"local"`）；非法值回落 `"local"`。空 base 按协议取默认值（opencode → `DEFAULT_OPENCODE_BASE`，hosted → `DEFAULT_HOSTED_BASE`，local → `DEFAULT_LOCAL_BASE`）。合法协议集合改为 `("local", "hosted", "opencode")`。
- model 默认值：`default_model = DEFAULT_OPENCODE_MODEL if protocol == "opencode" else DEFAULT_MODEL`，`self.model = str(cfg.get("jev_model") or env.get("JEV_MODEL") or default_model).strip()`。
- 会话 ID：`self.session = str(cfg.get("opencode_session") or env.get("OPENCODE_SESSION") or "").strip() or ("ses_" + uuid.uuid4().hex[:32])`。
- 新增方法：
  ```python
  def _systemone_url(self):
      base = self.base.rstrip("/")
      if base.endswith("/v1/systemone"):
          return base
      return base + "/v1/systemone"
  ```
- `_post(self, path, payload)`：当 `path` 以 `http://` 或 `https://` 开头时直接用作 URL，否则维持 `self.base + path`；`self.protocol == "opencode"` 时加 `headers["x-opencode-session"] = self.session`。
- `status()`：`"model": self.model if self.protocol in ("hosted", "opencode") else "jev-decide"`。
- `decide()`：`if self.protocol in ("hosted", "opencode"): out = self._decide_systemone(...)`；把 `_decide_hosted` 重命名为 `_decide_systemone`，其中 `self._post("/v1/systemone", payload)` 改为 `self._post(self._systemone_url(), payload)`；文件顶部 docstring 的协议说明补上 opencode（`POST {base}/v1/systemone`，默认 base/model、`x-opencode-session`）。

- [ ] **Step 4: 同步 webui 副本并验证**

Run: `cp window/jev.py webui/jev.py && cmp window/jev.py webui/jev.py && python -m unittest tests.test_jev -v`
Expected: 全部 PASS，`cmp` 退出码 0。

- [ ] **Step 5: 提交**

```bash
git add docs/superpowers/specs/2027-01-02-opencode-decision-design.md docs/superpowers/plans/2027-01-02-opencode-decision.md window/jev.py webui/jev.py tests/test_jev.py
git commit -m "feat(jev): add opencode-go System One decision protocol"
```

---

### Task 2: opencode 错误 JSON 格式化

**Files:**
- Modify: `window/jev.py`（新增模块级 `_format_http_error`、`_post` 的非 2xx 分支）
- Modify: `webui/jev.py`（复制 `window/jev.py`）
- Test: `tests/test_jev.py`

**Interfaces:**
- Consumes: Task 1 的 `JevClient._post`、`JevClient.decide`。
- Produces: `_format_http_error(status: int, text: str) -> str`（模块级函数）。

- [ ] **Step 1: 写失败测试并加错误注入开关**

`FakeJevHandler` 增加类属性 `error_response = None`，`setUp` 里重置为 `None`；`do_POST` 记录请求后立即：
```python
        if type(self).error_response is not None:
            code, obj = type(self).error_response
            self._send(code, obj)
            return
```

在 `JevClientTests` 新增：

```python
    def test_format_http_error_json_variants(self):
        from window.jev import _format_http_error

        msg = _format_http_error(
            429,
            json.dumps(
                {
                    "type": "error",
                    "error": {
                        "type": "GoUsageLimitError",
                        "message": "OpenCode Go usage limit reached (5-hour, resets in 2h 10m).",
                    },
                }
            ),
        )
        self.assertIn("HTTP 429", msg)
        self.assertIn("GoUsageLimitError", msg)
        self.assertIn("usage limit reached", msg)
        msg2 = _format_http_error(
            400, json.dumps({"error": {"type": "invalid_request_error", "message": "bad model"}})
        )
        self.assertEqual(msg2, "HTTP 400 invalid_request_error: bad model")
        self.assertEqual(_format_http_error(500, "plain failure"), "HTTP 500 plain failure")
        self.assertEqual(_format_http_error(502, ""), "HTTP 502")

    def test_opencode_error_response_parsed_into_decision_error(self):
        c = JevClient(
            {
                "jev_enabled": True,
                "jev_protocol": "opencode",
                "jev_base_url": self.base,
                "jev_api_key": "oc-test-key",
                "jev_timeout": 5,
            }
        )
        FakeJevHandler.error_response = (
            429,
            {
                "type": "error",
                "error": {
                    "type": "GoUsageLimitError",
                    "message": "OpenCode Go usage limit reached (5-hour, resets in 2h 10m).",
                },
            },
        )
        for _ in range(2):  # 两次失败触发熔断
            res = c.noul("q", state="s")
            self.assertFalse(res["ok"])
            self.assertIn("GoUsageLimitError", res["error"])
            self.assertIn("usage limit reached", res["error"])
        self.assertTrue(c.status()["cooling_down"])
```

- [ ] **Step 2: 运行测试确认失败**

Run: `python -m unittest tests.test_jev.JevClientTests.test_format_http_error_json_variants tests.test_jev.JevClientTests.test_opencode_error_response_parsed_into_decision_error -v`
Expected: FAIL（`_format_http_error` 不存在；错误文本缺少 `GoUsageLimitError`）。

- [ ] **Step 3: 实现 `_format_http_error` 并接入 `_post`**

模块级函数：解析 `text` 为 JSON dict；若 `j["error"]` 是 dict，取 `error.type` 与 `error.message`/`error.detail`；否则取顶层 `type`（值为 `"error"` 时不作为类型前缀）和 `error`（字符串）或 `message`；有类型或 message 时返回 `"HTTP {status} {type}: {message[:300]}"`（缺一项则省略对应部分，type 为 `"error"` 不加前缀）；JSON 解析失败或提取不到时返回 `f"HTTP {status} {text.strip()[:300]}".strip()`。`_post` 中 `if status >= 400: raise RuntimeError(_format_http_error(status, text))`。

- [ ] **Step 4: 同步副本并验证**

Run: `cp window/jev.py webui/jev.py && cmp window/jev.py webui/jev.py && python -m unittest tests.test_jev -v`
Expected: 全部 PASS。

- [ ] **Step 5: 提交**

```bash
git add window/jev.py webui/jev.py tests/test_jev.py
git commit -m "feat(jev): parse opencode-go error payloads into readable errors"
```

---

### Task 3: 配置示例、文档、jev.env 与环境接线

**Files:**
- Modify: `window/config.example.json`
- Modify: `window/README.md`（Jev 配置段约 269-289 行）
- Modify: `webui/start.sh`
- Modify: `.gitignore`
- Modify (仓库外, 不入库): `~/cua-work/remote/cua-agent/config.json`
- Create (未入库): `webui/jev.env`

**Interfaces:**
- Consumes: Task 1/2 的 `opencode` 协议与 `JEV_*` 环境变量读取。
- Produces: 无代码接口。

- [ ] **Step 1: 更新示例配置与文档**

`window/config.example.json` 的 jev 字段改为：

```json
  "jev_enabled": false,
  "jev_priority": false,
  "jev_min_confidence": 0.6,
  "jev_direct_answer": true,
  "jev_step_router": true,
  "jev_protocol": "opencode",
  "jev_base_url": "https://opencode.ai/inference/go/systemone",
  "jev_api_key": "",
  "jev_model": "gemini-decision-1",
  "jev_timeout": 12,
  "jev_guard": true,
  "jev_guard_threshold": 0.6,
  "jev_screen_untrusted": true,
  "jev_screen_threshold": 0.6,
  "jev_use_screenshot": false
```

`window/README.md` 的 Jev 配置段：把 `jev_protocol`/`jev_base_url`/`jev_model` 示例改为 opencode 值，并新增一条协议说明：

```markdown
- `jev_protocol: "opencode"`（别名 `opencode-go` / `go` / `systemone`）→ `POST {base}/v1/systemone`，即 OpenCode Go 的 System One 决策接口：默认 `jev_base_url` 为 `https://opencode.ai/inference/go/systemone`、默认 `jev_model` 为 `gemini-decision-1`（Gemini Decision 1；注意没有 `gemini-decision-v1` 这个 ID），需 `jev_api_key`（OpenCode Go key）。`jev_base_url` 含 `opencode.ai` 时自动识别为 opencode 协议；请求带 `x-opencode-session` 头（`OPENCODE_SESSION` 或自动生成 `ses_...`）；opencode 协议默认不发截图（`jev_use_screenshot` 默认 `false`）。
```

离线单测那句补上“opencode 协议”。

- [ ] **Step 2: start.sh 兜底加载 jev.env，忽略该文件**

`webui/start.sh` 在 `proxy.env` 代码块之后加入：

```bash
# 本地/部署的 Jev 决策模型密钥等环境变量（不入库）
if [ -f webui/jev.env ]; then
  set -a
  # shellcheck disable=SC1091
  . webui/jev.env
  set +a
fi
```

`.gitignore` 在 `.env.local` 之后加一行 `webui/jev.env`。

- [ ] **Step 3: 写入真实 key 的未入库文件**

创建 `webui/jev.env`（chmod 600），内容：

```dotenv
JEV_ENABLED=true
JEV_PROTOCOL=opencode
JEV_BASE_URL=https://opencode.ai/inference/go/systemone
JEV_MODEL=gemini-decision-1
JEV_API_KEY=<用户本次提供的 opencode-go key，仅写入未入库文件>
```

在仓库外的 `~/cua-work/remote/cua-agent/config.json` 增加字段（保留原 `api_*` 字段）：

```json
    "jev_enabled": true,
    "jev_protocol": "opencode",
    "jev_base_url": "https://opencode.ai/inference/go/systemone",
    "jev_model": "gemini-decision-1",
    "jev_api_key": "<用户本次提供的 opencode-go key，仅写入未入库文件>"
```

- [ ] **Step 4: 验证配置与密钥隔离**

Run:
```bash
bash -n webui/start.sh && echo start.sh OK
python -m json.tool window/config.example.json >/dev/null && echo example OK
python -m json.tool ~/cua-work/remote/cua-agent/config.json >/dev/null && echo remote OK
git status --short
git grep -nE 'oc_sk_[A-Za-z0-9]{10,}' || echo "key not in repo"
python -m unittest discover -s tests -v
```
Expected: start.sh/JSON OK；`git status` 不含 `webui/jev.env`；`git grep` 无命中；全量单测 PASS。

- [ ] **Step 5: 提交**

```bash
git add .gitignore window/config.example.json window/README.md webui/start.sh
git commit -m "docs(jev): document opencode-go protocol and wire jev.env"
```

---

### Task 4: 最终核对

- [ ] **Step 1: 全量验证**

Run:
```bash
python -m unittest discover -s tests -v
python -m py_compile window/jev.py webui/jev.py
cmp window/jev.py webui/jev.py && echo "jev copies identical"
git status --short
git log --oneline origin/main..HEAD
```
Expected: 单测全绿、编译通过、`jev copies identical`、工作区干净、分支上有 3 个提交（加设计/计划文档的提交）。

- [ ] **Step 2: 报告**

说明改动、测试结果、key 存放位置，以及真实联调仍被 5 小时 Go 额度限制（`resetsAt` 2027-01-02T12:00:41Z）阻塞，重置后可用 `/v1/systemone` 实测确认解析。
