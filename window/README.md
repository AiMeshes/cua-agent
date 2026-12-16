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
