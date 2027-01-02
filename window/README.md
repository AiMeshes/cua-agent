# CUA Windows 客户端

一个在 Windows 本机运行的 CUA（Computer-Use Agent）客户端：agent 循环、工具执行都在本地，
模型通过 OpenAI 兼容接口（默认 OpenCode Go）调用。参考 `src/agent` 的网页 CUA 架构，
但把"浏览器沙箱"换成了 Windows 本地沙箱。

```
┌────────────── GUI (tkinter) / CLI ──────────────┐
│  任务输入 · 日志 · 截图预览 · 停止             │
└──────────────────────┬──────────────────────────┘
                       │
              WindowsAgent（本地循环）
                       │  tools / tool_calls
        ┌──────────────┴───────────────┐
        │                              │
  Sandbox（进程级）                GUI 工具（可选）
  · PowerShell + Job Object        · 截屏 / 点击 / 输入
  · 文件工具（root 内）            · 真实桌面，非沙箱
        │
   OpenCode Go（远端模型）
```

## 目录

```
window/
├─ app.py            # tkinter 桌面客户端
├─ cli.py            # 无界面入口（python -m window.cli）
├─ agent.py          # agent 循环与模型调用
├─ tools.py          # 工具 schema 与分发
├─ sandbox.py        # 本地沙箱（目录约束 + Job Object + 环境清洗）
├─ config.example.json
├─ requirements.txt
└─ run.bat
```

## 安装与配置

- 打包版 exe 内置默认模型配置（OpenCode Go + `deepseek-v4.1-flash`，见本地 `window/default_config.py`，
  该文件含 API key、已加入 `.gitignore`，不要提交），没有 `config.json` 也能直接运行；
  首次启动会自动在 exe 同目录生成一份 `config.json`。
- 右上角「配置」按钮可随时修改 API Base / API Key / 模型，保存到同目录 `config.json`。

源码运行：

```bat
python -m pip install -r window\requirements.txt
copy window\config.example.json window\config.json
:: 编辑 window\config.json，填入 api_base / api_key / api_model
```

也可以用环境变量 `CUA_WINDOW_CONFIG` 指向配置文件。
默认模型配置：`https://opencode.ai/inference/go/openai/v1` + `deepseek-v4.1-flash`。

## 使用

桌面客户端：

```bat
run.bat
:: 或
python -m window.app
```

无界面 / 脚本调用：

```bat
:: GUI 工具默认开启；纯文件/命令任务可加 --no-gui
python -m window.cli --task "在沙箱里创建 notes.txt，写入当前时间，然后读出来告诉我" --no-gui
python -m window.cli --task "打开记事本输入一段文字"
```

参数：`--root` 沙箱目录（默认 `%USERPROFILE%\CUA-Sandbox`）、`--gui` 启用 GUI 工具、
`--max-steps` 最大步数、`--config` 配置文件。

## 上下文长度管理与压缩

- 每步调用模型前估算上下文 tokens（消息历史 + 工具 schema + 截图按约 1500 计）；
- 默认上限 `context_limit = 128000`；估算超过 `context_compress_ratio × 上限`
  （默认 0.75，即约 96k）时自动压缩：
  - 把较早的完整步骤（assistant tool_calls + 对应 tool 结果）交给模型压缩成中文摘要；
  - 保留最近 `context_keep_steps`（默认 6）步原文；
  - 摘要以「[较早上下文压缩摘要]」注入消息，再次触发压缩时会合并旧摘要；
- 若模型接口直接返回上下文超限错误，会立即压缩（只保留最近 2 步）并重试一次；
- 桌面客户端状态栏实时显示 `上下文 ≈ xk / yk (z%)`，CLI 输出 `[context]` 行和压缩日志；
- 可在 `config.json` 中覆盖：

```json
{
  "context_limit": 128000,
  "context_compress_ratio": 0.75,
  "context_keep_steps": 6
}
```

> 估算为字符启发式（ASCII 约 4 字符/token，中文约 0.9 token/字），用于触发阈值，不是精确计费。

## 界面

- 顶部右侧有**模型下拉框**：启动时从 `{api_base}/models` 拉取当前订阅可用的 chat+tools 模型（OpenCode Go 约 32 个），
  选择后写回 `config.json` 的 `api_model`，下个任务生效；选到不支持图片输入的模型会提示关闭 GUI 工具。
  CLI 可用 `--model <id>` 临时覆盖。
- 窗口标题为“agent 客户端”；任务输入框按 **Enter** 直接触发“开始执行”并清空输入（Shift+Enter 换行），
  本次输入会以 `输入：…` 追加到运行日志；
- 运行日志只追加、自动滚动到底部，提交新任务不会清空或重刷旧日志；
- 主区域为可拖拽的 `PanedWindow`：左右拖动分隔条可调整“运行日志”与“屏幕截图/历史记忆”的宽度，
  面板随窗口一起伸展；
- 截图会随面板大小自动等比缩放；右侧 Notebook 标签页切换“屏幕截图 / 历史记忆”；
- 顶部状态栏显示模型与当前上下文占用。

## Steering 打断（运行中提交新指令）

- 运行中再次按 Enter / 点“发送新指令(Steer)”会走 steering：
  - 给正在运行的任务线程发送 steer 信号：正在执行的 PowerShell 工具被终止（Job Object + 进程树强杀），
    当前模型回复作废，原线程返回 `【原任务被打断】已执行：…` 后退出；
  - 新指令在**新的独立线程**启动，系统提示附带原任务的 `progress_summary()`（原任务、已执行动作、最近工具结果），
    让它接着做而不是从零开始；
  - 所有线程结束后在日志输出 `=== 归并结果 ===`（每个线程的任务、结果和归并摘要），状态更新并刷新记忆；
- 普通单任务仍输出 `=== 最终答案 ===`；“停止”按钮对所有线程生效。

## 多轮历史记忆

- 每个任务结束后记录一条 episode：时间、任务、最终答案、涉及文件、使用过的工具，
  保存到 `window/memory/session.json`；
- 下次运行时，最近记录会注入系统提示的「会话历史（跨任务记忆）」，支持
  “继续把刚才那个文件改一下”这类后续任务；
- 记录超过 12 条时，自动调用模型把较早记录压缩成摘要（保留最近 8 条原文），
  摘要同样入提示，避免上下文无限增长；
- 桌面客户端：“历史记忆”标签页查看/刷新/清空，顶部“使用历史记忆”开关；
- CLI：默认启用，`--no-memory` 关闭，`--clear-memory` 清空，
  `--session <path>` 指定记忆文件。

记忆是明文 JSON，可能包含任务内容；`window/memory/` 已加入 `.gitignore`。

## CodeAct 执行模式（默认）

- 默认 `execution_mode: "codeact"`：模型不再输出 JSON `tool_calls`，而是在回复中给出 ```python 代码块；
  客户端在**持久化 Python 会话**中执行，变量跨轮保留，stdout 与最后一个表达式的值作为“执行结果”回传。
- 代码块中可直接调用全部工具函数（`run_powershell`、`list_dir`、`read_file`、`write_file`、`screenshot`、`click`…、`finished(answer)`），
  可以在一次代码块里用循环/条件一次调用多个工具并处理中间结果；工具失败抛异常，可用 try/except 捕获。
- `finished(answer)` 立即结束任务并提交答案；单个代码块执行超过 120 秒判超时。
- Steering / 停止在代码块中通过工具调用前的 abort 检查生效（`_RunAborted`）。
- 原有 function calling 保留为回退：`config.json` 设 `"execution_mode": "tools"`，或 CLI 加 `--mode tools`。

## 工具

| 工具 | 说明 | 是否沙箱内 |
|---|---|---|
| `run_powershell` | 在沙箱目录执行 PowerShell，默认 60s 超时 | 进程受限 |
| `list_dir` / `read_file` / `write_file` / `make_dir` / `delete_path` | 文件操作，路径必须落在沙箱根目录 | 是 |
| `screenshot` | 截屏并保存到沙箱 | 否 |
| `click` / `move_mouse` / `drag` / `type_text` / `press_key` / `hotkey` / `scroll` | 鼠标键盘操作 | 否 |
| `open_app` / `list_windows` / `activate_window` | 启动程序、窗口管理 | 否 |
| `clipboard_get` / `clipboard_set` | 剪贴板读写 | 否 |
| `wait` / `screen_info` | 等待、屏幕尺寸与鼠标位置 | 是 |
| `finished` | 提交最终答案 | — |

GUI 工具默认开启（桌面客户端勾选框、CLI 的 `--gui` 默认值），可用 `--no-gui` 或取消勾选关闭。
启用后每轮会自动附上一张当前屏幕截图作为视觉输入。

## 沙箱边界（重要）

已实现：

- 文件工具路径必须位于沙箱根目录，`..` 越界会被拒绝；
- PowerShell 运行在 Job Object 中：内存上限（默认 1 GB）、进程数上限（默认 8）、
  kill-on-close，命令超时会被强制结束；
- 子进程环境变量清洗：`USERPROFILE` / `TEMP` / `APPDATA` 指向沙箱内；
- 命令输出截断到 20k 字符。

**没有实现**（不要误以为是完整隔离）：

- 不是虚拟机/容器级隔离：PowerShell 仍可按绝对路径读取沙箱外文件，也可联网；
- 未做网络白名单、未降权（以当前用户身份运行）；
- GUI 工具操作的是真实桌面，不受沙箱限制。

因此：只适合运行自己可控的任务；执行不受信任的代码请用 Windows Sandbox（专业版/企业版）、
Hyper-V 或容器等真正的隔离环境。

## 打包为 exe（PyInstaller）

```bat
python -m pip install pyinstaller
window\build_exe.bat
```

- 入口为仓库根目录的 `window_entry.py`；产物为 `dist\agent客户端.exe`（onefile + windowed）
- 打包后 `config.json` 与 `memory/` 位于 exe 同级目录（不再写 `_MEIPASS` 临时目录）；
- 沙箱 `.bin\python.cmd` 不能指向 exe 自身，会自动查找本机真实 Python（注册表 / PATH（跳过 WindowsApps 商店别名）/ 常见安装目录），
  找不到时写入报错 shim，避免商店别名在清洗环境下挂起；
- 把 `config.json` 放到 exe 同目录即可运行。

## 安全建议

- 不要把 `window/config.json` 提交到公开仓库（key 会泄露）；
- 首次使用先跑只读任务，确认行为；
- GUI 工具默认开启：启用时每轮会把**整屏截图**发给模型。纯文件/命令任务建议加
  `--no-gui` 或取消勾选；
- 紧急停止：把鼠标移到屏幕左上角可触发 pyautogui 的 FAILSAFE，或点客户端“停止”；
- 建议给沙箱目录单独建盘/目录，定期清理。

## 语音模式（接近全双工的语音输入 / 输出）

勾选界面上的「语音模式」后，客户端变为可语音对话的形态（不动模型）：

- **语音输入**：麦克风 16 kHz 单声道 → Silero VAD（sherpa-onnx）端点检测 → SenseVoice 离线识别（中/英/日/韩/粤，带标点）→ 文本直接进入任务/Steering 流程（运行中说话 = 新指令打断当前任务）。
- **语音输出**：模型最终答案经 `clean_for_tts` 去掉代码块/Markdown 后按句切分，用 **edge-tts**（`zh-CN-XiaoxiaoNeural`，在线）逐句合成并播放；网络不可用时自动回退到 Windows SAPI（Huihui，离线）。
- **语音打断（barge-in）**：播报期间麦克风保持开启；一旦检测到用户说话（音量门限 `max(voice_echo_factor × 播报 RMS, voice_echo_floor)` 防外放回声误触发），立即停止播报并把识别文本作为新指令提交（走既有 `request_steer` 打断）。建议戴耳机；外放时可调大 `voice_echo_factor` 或取消勾选「语音打断」。
- 「静音」按钮可手动停止播报；收到语音指令会先回一声「好的」（`voice_ack: false` 可关）。

### 模型目录（voice_models，放在 exe 同级目录或在 config.json 指定）

```
voice_models/
  vad/silero_vad.onnx                          # Silero VAD v5 (~0.6 MB)
  sense-voice/model.int8.onnx + tokens.txt     # SenseVoice-Small int8 (~239 MB)
```

来源（hf-mirror 可下）：`csukuangfj/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17` 的 `model.int8.onnx`、`tokens.txt`；`silero_vad.onnx` 取 sherpa-onnx 兼容版（如 HF `R4kSo1997/sherpa-onnx-silero-vad-v5`）。

### 可选配置（config.json）

```json
{
  "voice_models_dir": "C:/path/to/voice_models",
  "voice_tts_voice": "zh-CN-XiaoxiaoNeural",
  "voice_tts_prefer": "edge",
  "voice_input_device": null,
  "voice_output_device": null,
  "voice_barge_in": true,
  "voice_echo_factor": 0.5,
  "voice_echo_floor": 0.02,
  "voice_ack": true
}
```

说明：语音输入延迟 ≈ VAD 尾点（0.6 s 静音）+ SenseVoice 识别（短句约 0.2–0.5 s）+ 模型首 token 时间，属于"体验接近全双工"的抢答式双工（随时可插话打断），不是模型级 80 ms 时间块的全双工。新依赖见 `requirements.txt`（numpy / sounddevice / soundfile / sherpa-onnx / edge-tts）。

### 终端回显与无头 CLI 语音模式

- **桌面客户端**：勾选语音模式后，所有 `[voice]` 开头的行（含 `[voice] 识别：<识别文本>`、打断提示等）除写入界面「运行日志」外，**同时回显到终端 stdout**——用 `python -m window.app` 从控制台启动，或在 cmd/PowerShell 里直接运行 `agent-client.exe`（通过 `AttachConsole` 附着父控制台）即可看到；双击启动无控制台时不输出。可在 config.json 用 `"voice_echo_stdout": false` 关闭。
- **无头 CLI 语音循环**（完全在终端里，不需要窗口）：

```bat
python -m window.cli --voice --no-gui
:: 可选：--task "初始任务"、--voice-no-barge-in（半双工）、--max-steps N
```

  终端里会实时打印 `[voice-state]`（loading/listening/hearing/recognizing/speaking）、`[voice] 识别：<文本>`、`=== 任务 ===` / `=== ANSWER ===`；识别文本直接提交给 agent，答案自动语音播报；agent 运行中或播报中说话 = Steering 打断（旧任务作废、带进度摘要开新任务）。模型目录通过 `voice_models_dir` 配置或环境变量 `CUA_VOICE_MODELS` 指定（CLI 源码运行时需指定）。

### 识别语言（voice_asr_language）

SenseVoice 是中日英韩粤多语种模型，默认 `language="auto"` 会在很短的片段/低音量/噪声段上误判语种（中文被识别成日文假名，例如「点じうん」）。现在默认 **`voice_asr_language: "zh"`** 强制按中文解码；需要识别英语/日语等可在 config.json 改成 `en` / `ja` / `ko` / `yue` / `auto`。同时把 VAD `min_speech_duration` 提到 0.3 s、最短提交片段提到 0.25 s，过滤掉咳嗽/碰麦等短噪声。

## 思考强度（reasoning_effort）

`config.json` 可设 `"reasoning_effort": "low"`（或 `medium`/`high`；不写则不传、由服务端默认）。所有模型调用（CodeAct 主循环、tools 回退、上下文压缩摘要；网页版 `webui/local_agent.py`）都会带 `reasoning_effort` 参数。当前 `Downloads\config.json` 已设为 `low`。

## Jev 决策层（System 1，与 Cline 的 CUA + Jev 同款思路）

把「LLM 规划/写代码/写文本」和「Jev 做快速有界决策」分开：Jev 不生成文本，只回答 `choice` / `noul` / `score` 并给出校准概率。实现见 `window/jev.py`（`webui/jev.py` 同步一份），Windows 客户端与 SCNet 网页版 `webui/local_agent.py` 都已接入。

- **jev-browser**（网页版）：`browser_jev_pick(goal)` 把当前页面可交互元素变成有界动作清单（点击/填写/滚动/返回/回车/完成），交给 Jev 选下一步；`browser_jev_act(goal, max_steps=5, text='')` 让 Jev 连续挑选并由浏览器驱动执行，停下后由 LLM 检查截图/页面确认（对应 Cline 的「Jev 点、Cline 验」）。本地协议默认把页面截图 base64 一起放进 state（JEV-27B-VL 是视觉决策模型）。
- **jev-guard**：`run_bash` / `run_powershell` / `write_file` / `delete_path` / `browser_fill` 执行前先问 Jev（allow/block 两桶）；`P(block) >= jev_guard_threshold` 时阻止（抛 `RuntimeError`），LLM 需改用更安全的做法。Jev 不可用/报错时 **fail-open**（保持原行为）。
- **jev-screen**：`browser_text` / `browser_read` / `fetch_url` / `web_search` 等不可信内容若疑似提示注入，结果前置 `[JEV 安全提示]` 或带 `jev_warning`。
- **jev_decide**：CodeAct 命名空间里的通用入口 `jev_decide(kind, question, state='', options=None)`，以及 `jev_status()`。

配置（`config.json`；也支持环境变量 `JEV_ENABLED` / `JEV_PROTOCOL` / `JEV_BASE_URL` / `JEV_API_KEY` / `JEV_MODEL`）：

```json
{
  "jev_enabled": true,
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
}
```

- `jev_protocol: "local"` → `POST {base}/v1/decide`（JEV-27B-VL / `serve_decide.py` 兼容）；
- `jev_protocol: "hosted"` → `POST {base}/v1/systemone`（jevmodel.org / TypeSafe hosted Jev，`jev_base_url` 默认 `https://jevmodel.org`，`jev_model` 默认 `jev-latest`，需 `jev_api_key`）；
- `jev_protocol: "opencode"`（别名 `opencode-go` / `go` / `systemone`）→ `POST {base}/v1/systemone`，即 OpenCode Go 的 System One 决策接口：默认 `jev_base_url` 为 `https://opencode.ai/inference/go/systemone`、默认 `jev_model` 为 `gemini-decision-1`（Gemini Decision 1；注意没有 `gemini-decision-v1` 这个 ID），需 `jev_api_key`（OpenCode Go key）。`jev_base_url` 含 `opencode.ai` 时自动识别为 opencode 协议；请求带 `x-opencode-session` 头（`OPENCODE_SESSION` 或自动生成 `ses_...`）；opencode 协议默认不发截图（`jev_use_screenshot` 默认 `false`）。
- 不写 `jev_base_url` / `jev_api_key` 且未设 `jev_enabled` 时，Jev 默认关闭，逻辑与原来完全一致；连续 2 次调用失败会熔断 60 秒并自动回退。

### Jev 优先模式（`jev_priority: true`，Jev 不可用时降级纯 DeepSeek）

给 Windows 客户端（exe）设置 `"jev_priority": true`（或 `"agent_mode": "jev_first"`，环境变量 `CUA_AGENT_MODE=jev_first`）后，任务按以下顺序执行：

1. **健康探测**：每个任务开始先向 Jev 发一个极短的 `noul` 健康检查。Jev 未启用、冷却中、超时或报错 → 立即写日志 `[jev] ... 自动降级纯 DeepSeek 模式`，本任务完全走原来的 DeepSeek CodeAct/tools 循环，不再等 Jev。
2. **Jev 直答快路径**：任务是“是不是/对吗/可以吗”这类是/否判断，或“A还是B”“A、B、C哪个/选一个”这类单选题时，先问 Jev；置信度 ≥ `jev_min_confidence`（默认 0.6）就直接返回答案，不调用 DeepSeek。涉及操作（打开/点击/搜索/下载/写文件…）、开放问题（为什么/怎么/是什么…）或实时信息（今天/天气/价格/租金…）不做直答，直接交给 DeepSeek。
3. **每步 Jev 路由（CodeAct）**：每执行完一段代码，先让 Jev 在候选中选下一步处理方式：`retry_hint`（上一步报错/失败 → 提示 DeepSeek 换更简单方法）、`finish`（上一步纯文本结果已足以回答问答类任务 → 直接收尾，不再调用 DeepSeek）、`deepseek_plan`（默认，交 DeepSeek 规划下一步）。`finish`/`retry_hint` 需要比 `jev_min_confidence` 高 0.15 的置信度才生效。
4. **护栏与筛查**：`jev-guard` / `jev-screen` 照常生效，且优先于 DeepSeek 工具调用执行。
5. **运行中降级**：Jev 任何一次调用失败或不可用 → 立即 `[jev] ... 自动降级：本任务后续纯用 DeepSeek 模式`，本任务内不再调用 Jev（护栏/筛查也跳过，即 fail-open），熔断 60 秒后下一个任务再重新探测。

新增配置项（`config.json`）：

```json
{
  "jev_priority": true,
  "jev_min_confidence": 0.6,
  "jev_direct_answer": true,
  "jev_step_router": true
}
```

离线单测：`python -m unittest tests.test_jev -v`（内置假 Jev HTTP 服务，覆盖 local / hosted / opencode 协议、护栏、提示注入筛查、候选动作构建，以及 Jev 优先直答/步骤路由/不可用降级纯 DeepSeek）。
