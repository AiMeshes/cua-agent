# CUA macOS 客户端

一个在 macOS 本机运行的 CUA（Computer-Use Agent）客户端，功能对齐 `window/` 里的 Windows 客户端：
agent 循环、工具执行都在本地，模型通过 OpenAI 兼容接口（默认 OpenCode Go）调用。
把 Windows 版的 PowerShell / Job Object / pyautogui 换成了 macOS 的 zsh / 进程组 / CoreGraphics。

```
┌────────────── GUI (tkinter) ──────────────┐
│  任务输入 · 日志 · 截图预览 · 停止        │
└──────────────────────┬────────────────────┘
                       │
               MacAgent（本地循环）
                       │  tools / tool_calls
        ┌──────────────┴───────────────┐
        │                              │
  Sandbox（进程级）                GUI 工具（可选）
  · zsh + 进程组清理               · 截屏 / 点击 / 输入
  · 文件工具（root 内）            · CoreGraphics / osascript
        │
   OpenCode Go（远端模型）
```

## 目录

```
mac/
├─ window/
│  ├─ app.py         # tkinter 桌面客户端
│  ├─ agent.py       # agent 循环与模型调用（CodeAct / function calling）
│  ├─ tools.py       # 工具 schema 与分发（CoreGraphics ctypes）
│  ├─ sandbox.py     # 本地沙箱（目录约束 + 进程组清理 + 环境清洗）
│  ├─ memory.py      # 多轮历史记忆
│  └─ __init__.py
├─ window_entry.py   # 入口（GUI；支持 --check / --selftest）
├─ test_client.py    # 本地 smoke tests（不需要真实模型 API）
├─ build_mac.sh      # 打包 .app + DMG
├─ make_icon.py      # 生成 app.icns
├─ config.example.json
└─ requirements.txt
```

## 安装与配置

源码运行（macOS 14+，Python 3.12）：

```bash
python3 -m pip install -r mac/requirements.txt
cp mac/config.example.json mac/config.json
# 编辑 mac/config.json，填入 api_base / api_key / api_model

python3 mac/window_entry.py          # 或 cd mac && python3 -m window.app
python3 mac/window_entry.py --check  # 检查配置
python3 mac/test_client.py           # 本地测试
```

配置文件查找顺序（命中第一个有效的即用）：

1. 环境变量 `CUA_MAC_CONFIG`（或 `CUA_WINDOW_CONFIG`）
2. `~/Library/Application Support/CUA-Agent/config.json`（在界面里切换模型时会写到这里）
3. 打包后的 `.app/Contents/Resources/config.json`（或可执行文件同目录）
4. `mac/config.json`、仓库根目录 `config.json`

首次使用需在“系统设置 → 隐私与安全性”中为终端 / `agent客户端.app` 授予
**辅助功能**（点击、键盘）和 **屏幕录制**（截图）权限。

## 使用

桌面客户端：

```bash
python3 mac/window_entry.py
```

- 顶部模型下拉框：启动时从 `{api_base}/models` 拉取可用模型，选择后写回配置，下个任务生效；
- 任务输入框按 **Enter** 执行（运行中提交 = Steering 打断），Shift+Enter 换行；
- 状态栏显示上下文占用；右侧可切换“屏幕截图 / 历史记忆”；
- “停止”按钮对所有线程生效；UI 文案和 Windows 版保持一致（标题“agent 客户端”）。

## 功能

- **执行模式**：默认 `execution_mode: "codeact"`——模型输出 ```python 代码块，在持久化 Python 会话中执行，
  变量跨轮保留，可直接调用全部工具（`run_shell`、文件工具、`screenshot`、`click`…、`finished(answer)`）；
  `"tools"` 回退为经典 function calling。
- **Steering 打断**：运行中提交新指令会终止当前执行、把原任务进度摘要带给新线程，结束后输出 `=== 归并结果 ===`。
- **多轮历史记忆**：每个任务记录一条 episode 到
  `~/Library/Application Support/CUA-Agent/memory/session.json`，超出阈值后由模型压缩较早记录。
- **上下文管理**：按 `context_limit`（默认 128000）、`context_compress_ratio`（默认 0.75）、
  `context_keep_steps`（默认 8）自动压缩；接口返回超限时立即压缩并重试。
- **多步上限**：默认 `max_steps = 30`。

## 工具

| 工具 | 说明 | 是否沙箱内 |
|---|---|---|
| `run_shell` | 在沙箱目录用 `zsh -f -c` 执行命令，默认 60s 超时，超时/停止时杀整个进程组 | 进程受限 |
| `list_dir` / `read_file` / `write_file` / `make_dir` / `delete_path` | 文件操作，路径必须落在沙箱根目录（realpath 防越界和符号链接逃逸） | 是 |
| `screenshot` | 用 `screencapture` 截屏并保存到沙箱 | 否 |
| `click` / `move_mouse` / `drag` / `type_text` / `press_key` / `hotkey` / `scroll` | CoreGraphics 事件操作鼠标键盘 | 否 |
| `open_app` / `list_windows` / `activate_window` | `open` / osascript 启动程序、窗口管理 | 否 |
| `clipboard_get` / `clipboard_set` | `pbpaste` / `pbcopy` 读写剪贴板 | 否 |
| `wait` / `screen_info` | 等待、屏幕尺寸与鼠标位置 | 是 |
| `finished` | 提交最终答案 | — |

GUI 工具默认开启（桌面客户端勾选框），每轮会自动附上一张当前屏幕截图作为视觉输入。
使用不支持图片输入的模型时请取消勾选。

## 沙箱边界（重要）

已实现：

- 文件工具路径必须位于沙箱根目录（默认 `~/CUA-Sandbox`）；
- shell 命令用清洗过的环境变量和独立进程组运行，超时或停止时强杀整个进程组；
- 临时目录位于沙箱内，输出截断到 20k 字符。

**没有实现**（不要误以为是完整隔离）：

- 不是虚拟机/容器级隔离：zsh 仍可按绝对路径读取沙箱外文件，也可联网；
- GUI 工具操作的是真实桌面，不受沙箱限制（权限与当前用户一致）。

因此：只适合运行自己可控的任务；执行不受信任的代码请使用虚拟机 / 容器等真正的隔离环境。

## 打包为 .app / DMG

```bash
cd mac
./build_mac.sh
```

- `build_mac.sh` 用 PyInstaller（`--windowed`）构建 `dist/agent客户端.app`，然后生成
  `dist/agent客户端-mac-arm64.dmg`（内含 `.app` 和 `/Applications` 快捷方式）；
- `make_icon.py` 生成 `app.icns`（已有则跳过）；
- 构建时排除 torch / pandas / scipy / numba / pyarrow 等无关重型依赖，DMG 约 29 MB；
- 若 `mac/config.json` 存在，会打包进 `Contents/Resources/config.json` 作为默认可用的配置；
- 产物只做 ad-hoc 签名，未做 Apple 公证：首次打开若被拦截，需在“系统设置 → 隐私与安全性”中允许，
  或右键 → 打开。

## 安全建议

- 不要把 `mac/config.json`、`~/Library/Application Support/CUA-Agent/` 提交到仓库（key 和记忆会泄露）；
- 首次使用先跑只读任务，确认行为；
- GUI 工具默认开启：启用时每轮会把**整屏截图**发给模型，纯文件/命令任务建议取消勾选；
- 紧急停止：点客户端“停止”按钮。

## 与 Windows 版的差异

- shell：PowerShell + Job Object → `zsh` + 进程组强杀；
- 输入模拟：pyautogui → CoreGraphics（ctypes，无第三方依赖）+ osascript；
- 剪贴板：pyperclip → `pbpaste` / `pbcopy`；
- 配置/记忆目录：exe 同目录 → `~/Library/Application Support/CUA-Agent/`；
- 打包：`build_exe.bat`（onefile exe）→ `build_mac.sh`（`.app` + DMG）。
