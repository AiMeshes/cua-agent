"""Agent loop for the macOS CUA client (OpenAI-compatible function calling + CodeAct)."""

import ast
import base64
import io
import json
import os
import re
import sys
import threading
import time
import traceback

from PIL import Image
from openai import OpenAI

from .sandbox import Sandbox
from .tools import (
    GUI_TOOL_NAMES,
    TOOL_NAMES,
    TOOL_SCHEMAS,
    dispatch,
    grab_screenshot,
)


APP_SUPPORT_DIR = os.path.join(
    os.path.expanduser("~"), "Library", "Application Support", "CUA-Agent"
)
USER_CONFIG_PATH = os.path.join(APP_SUPPORT_DIR, "config.json")
MEMORY_PATH = os.path.join(APP_SUPPORT_DIR, "memory", "session.json")

_RE_CODE_BLOCK = re.compile(
    r"```(?:python|py)?[ \t]*\r?\n(.*?)```", re.DOTALL | re.IGNORECASE
)

BUILTIN_MODELS = [
    "deepseek-v4.1-flash",
    "kimi-k3",
    "glm-5.3",
    "qwen3.8-flash",
    "minimax-m3",
    "grok-4.7",
    "hy4-flash",
    "glm-5.4",
]


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------
def _bundle_config_candidates():
    paths = []
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        paths.append(os.path.join(exe_dir, "config.json"))
        paths.append(os.path.join(os.path.dirname(exe_dir), "Resources", "config.json"))
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            paths.append(os.path.join(meipass, "config.json"))
            paths.append(os.path.join(os.path.dirname(meipass), "Resources", "config.json"))
    here = os.path.dirname(os.path.abspath(__file__))
    paths.append(os.path.join(here, "config.json"))
    paths.append(os.path.join(here, "..", "config.json"))
    return paths


def _candidate_config_paths(explicit=None):
    paths = []
    if explicit:
        paths.append(explicit)
    env_path = os.environ.get("CUA_MAC_CONFIG") or os.environ.get("CUA_WINDOW_CONFIG")
    if env_path:
        paths.append(env_path)
    paths.append(USER_CONFIG_PATH)
    paths.extend(_bundle_config_candidates())
    seen = set()
    out = []
    for p in paths:
        if not p:
            continue
        ap = os.path.abspath(os.path.expanduser(str(p)))
        if ap not in seen:
            seen.add(ap)
            out.append(ap)
    return out


def load_config(explicit=None):
    for path in _candidate_config_paths(explicit):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            continue
        if (
            isinstance(data, dict)
            and data.get("api_base")
            and data.get("api_key")
            and data.get("api_model")
        ):
            return data
    raise FileNotFoundError(
        "未找到有效配置：需要包含 api_base / api_key / api_model 的 config.json"
    )


def save_model_choice(new_model):
    cfg = load_config()
    cfg["api_model"] = str(new_model)
    parent = os.path.dirname(USER_CONFIG_PATH)
    os.makedirs(parent, exist_ok=True)
    tmp = USER_CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=4)
    os.replace(tmp, USER_CONFIG_PATH)
    return cfg


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def extract_code_block(text):
    if not text:
        return None
    m = _RE_CODE_BLOCK.search(text)
    if not m:
        return None
    code = m.group(1).strip()
    return code or None


def _image_b64(path, max_side=1600):
    with Image.open(path) as img:
        img.thumbnail((max_side, max_side))
        if img.mode != "RGB":
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def estimate_text_tokens(text):
    """Rough token estimate: ASCII ~4 chars/token, CJK ~0.9 tokens/char."""
    text = text or ""
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    other = len(text) - ascii_chars
    return int(ascii_chars / 4) + int(other * 0.9) + 1


def _group_units(rest):
    units = []
    i = 0
    n = len(rest)
    while i < n:
        m = rest[i]
        role = m.get("role")
        if role == "assistant" and m.get("tool_calls"):
            ids = {tc.get("id") for tc in m["tool_calls"] if tc.get("id")}
            group = [m]
            i += 1
            while i < n and rest[i].get("role") == "tool":
                if ids and rest[i].get("tool_call_id") not in ids:
                    break
                group.append(rest[i])
                i += 1
            units.append(group)
        elif role == "tool":
            group = [m]
            i += 1
            while i < n and rest[i].get("role") == "tool":
                group.append(rest[i])
                i += 1
            units.append(group)
        else:
            units.append([m])
            i += 1
    return units


def _brief_message(m, max_chars=800):
    role = m.get("role")
    content = m.get("content")
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                if p.get("type") == "text":
                    parts.append(str(p.get("text") or ""))
                elif p.get("type") == "image_url":
                    parts.append("[图片]")
        content = " ".join(parts)
    text = f"{role}: {content or ''}"
    if m.get("tool_calls"):
        calls = []
        for tc in m["tool_calls"]:
            fn = tc.get("function") or {}
            calls.append(
                f"{fn.get('name', '?')}({str(fn.get('arguments') or '')[:300]})"
            )
        text += " [tool_calls: " + "; ".join(calls) + "]"
    return text[:max_chars]


def _is_context_error(err):
    s = str(err).lower()
    needles = (
        "context length",
        "context_length",
        "maximum context",
        "max context",
        "too many tokens",
        "token limit",
        "reduce the length",
        "context window",
        "prompt is too long",
        "input length",
    )
    return any(n in s for n in needles)


class _AbortFlag:
    def __init__(self, events):
        self._events = events

    def is_set(self):
        return any(e.is_set() for e in self._events)


class _CodeFinished(Exception):
    """Raised by finished() inside a CodeAct block to end the task."""

    def __init__(self, answer):
        self.answer = str(answer)
        super().__init__("finished")


class _RunAborted(Exception):
    """Raised inside a CodeAct block when stop/steer is requested."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


# --------------------------------------------------------------------------
# Agent
# --------------------------------------------------------------------------
class MacAgent:
    def __init__(
        self,
        config,
        sandbox,
        allow_gui=True,
        max_steps=30,
        on_log=None,
        on_screenshot=None,
        stop_event=None,
        memory=None,
        on_context=None,
        steer_context="",
    ):
        self.cfg = config
        self.memory = memory
        self.touched_files = set()
        self.used_tools = set()
        self._task = ""
        self._has_summary = False
        self._tool_tokens = None
        try:
            self.context_limit = int(config.get("context_limit") or 128000)
        except Exception:
            self.context_limit = 128000
        try:
            ratio = float(config.get("context_compress_ratio") or 0.75)
        except Exception:
            ratio = 0.75
        if not (0.1 <= ratio <= 0.98):
            ratio = 0.75
        self.context_ratio = ratio
        try:
            self.context_keep_steps = max(
                2, int(config.get("context_keep_steps") or 8)
            )
        except Exception:
            self.context_keep_steps = 8
        self.sandbox = sandbox
        self.allow_gui = bool(allow_gui)
        try:
            self.max_steps = max(1, int(max_steps or config.get("max_steps") or 30))
        except Exception:
            self.max_steps = 30
        self.on_log = on_log or (lambda *a: None)
        self.on_screenshot = on_screenshot or (lambda *a: None)
        self.on_context = on_context or (lambda *a: None)
        self.stop_event = stop_event or threading.Event()
        self.steer_event = threading.Event()
        self._steer_note = ""
        self._abort_flag = _AbortFlag((self.stop_event, self.steer_event))
        self.extra_context = (steer_context or "").strip()
        self._actions = []
        self._last_tool = ""
        mode = str(config.get("execution_mode") or "codeact").strip().lower()
        self.execution_mode = mode if mode in ("codeact", "tools") else "codeact"
        self.stats = {
            "steps": 0,
            "model_calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
        }
        self.transcript = []
        self.answer = ""
        self.model = config.get("api_model")
        self.session = os.environ.get("OPENCODE_SESSION") or (
            "ses_mac_" + os.urandom(8).hex()
        )
        self.client = OpenAI(
            base_url=config["api_base"],
            api_key=config["api_key"],
            timeout=180.0,
            max_retries=1,
            default_headers={
                "User-Agent": "cua-macos/1.0",
                "x-opencode-session": self.session,
            },
        )

    # ---------------------------------------------------------------- prompt
    def _system_prompt(self):
        if self.allow_gui:
            gui = (
                "已启用 GUI 工具：截图、点击、移动鼠标、拖拽、输入文本、按键、滚动、"
                "打开程序、列出/激活窗口、读写剪贴板。它们操作真实桌面，每轮会自动附带"
                "当前屏幕截图；坐标使用截图像素（原点在左上角，与屏幕坐标等比）。"
                "附带的图片就是当前屏幕，直接观察图片作答，不要用 shell 或文件工具去分析截图文件本身。"
            )
        else:
            gui = "GUI 工具未启用，只能使用沙箱内的命令和文件工具。"
        prompt = (
            f"你是一个运行在 macOS 本机的 CUA 智能体，通过工具自主完成任务。\n"
            f"沙箱根目录：{self.sandbox.root}\n\n"
            "## 工作方式\n"
            "- 所有文件工具的相对路径都相对沙箱根目录；不要尝试访问沙箱外路径。\n"
            "- 优先用 run_shell 完成操作；命令在沙箱目录中用 zsh 执行，默认 60 秒超时，"
            "超时会终止整个进程组。\n"
            "- 不要尝试提权、修改系统设置、安装系统服务或访问用户隐私目录（如 ~/Library、~/Documents 等沙箱外目录）。\n"
            f"- {gui}\n"
            "- macOS 快捷键使用 command / control / option / shift，例如 hotkey(['command', 'c'])。\n"
            "- 每步只做必要的操作；连续两步没有进展就换一种方法。\n"
            "- 对于模型能力、常识、概念类问题可直接回答，不要为了回答去翻查系统或用户文件。\n"
            "- 任务完成或无法完成时都调用 finished(answer='...')，不要空转。\n"
        )
        prompt += (
            "\n## 运行信息\n"
            f"- 当前模型：{self.model}\n"
            f"- 模型服务：OpenCode Go 网关（{self.cfg.get('api_base')}）\n"
            f"- 上下文预算上限（本地配置 context_limit）：{self.context_limit} tokens\n"
            f"- 当前时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
            "用户询问模型、服务或配置相关问题时，直接依据以上信息回答，不要翻查系统文件。\n"
        )
        if self.extra_context:
            prompt += (
                "\n## 被打断的原任务（供参考）\n"
                f"{self.extra_context}\n"
                "以上是用户发送新指令前原任务的进展；请在此基础上完成当前新指令，避免重复已完成的操作。\n"
            )
        if self.memory is not None and getattr(self.memory, "enabled", False):
            history = self.memory.render()
            if history:
                prompt += (
                    "\n## 会话历史（跨任务记忆）\n"
                    f"{history}\n"
                    "你可以利用这些历史继续用户的后续任务；需要细节时用文件工具查看沙箱内容。\n"
                )
        if self.execution_mode == "codeact":
            prompt += (
                "\n## 执行方式：CodeAct（Python 代码块）\n"
                "你不是通过 JSON 工具调用行动，而是输出一段可执行的 Python 代码来完成任务。\n"
                "- 每次回复用 ```python ... ``` 代码块给出要执行的代码（简单问题也可直接用文本回答）。\n"
                "- 代码在持久化 Python 会话中执行：变量跨轮保留；stdout 与最后一个表达式的值会作为“执行结果”返回给你。\n"
                "- 以下函数已注入，直接调用即可（不要 import 它们）：\n"
                "  run_shell(command, timeout=60) -> dict   # 在沙箱执行 zsh 命令，返回 {exit_code, output, timed_out, ...}\n"
                "  list_dir(path='.') -> list\n"
                "  read_file(path, max_chars=20000) -> str\n"
                "  write_file(path, content, append=False) -> str\n"
                "  make_dir(path) -> str ; delete_path(path) -> str\n"
                "  screenshot() -> dict\n"
                "  click(x, y, button='left', double=False) ; move_mouse(x, y, duration=0.2) ; drag(x1, y1, x2, y2, duration=0.5)\n"
                "  type_text(text) ; press_key(key) ; hotkey(keys) ; scroll(amount)\n"
                "  open_app(target) ; list_windows() ; activate_window(title)\n"
                "  clipboard_get() ; clipboard_set(text) ; wait(seconds) ; screen_info()\n"
                "  finished(answer)   # 提交最终答案并立即结束任务\n"
                "- 可以在代码里使用循环、条件、变量和 Python 标准库，一次调用多个工具并处理结果。\n"
                "- 工具失败会抛出异常，可用 try/except 捕获；单段代码不要写死循环，输出请 print 并保持精简。\n"
                "- 需要提交答案时务必调用 finished(answer='...')，不要只在文本里说完成。\n"
            )
        return prompt

    # --------------------------------------------------------------- helpers
    def _finish(self, answer):
        self.answer = answer
        if self.memory is not None and getattr(self.memory, "enabled", False):
            if self._task:
                try:
                    self.memory.add(
                        self._task,
                        answer,
                        files=sorted(self.touched_files),
                        tools=sorted(self.used_tools),
                    )
                    self.memory.maybe_compact(
                        client=self.client, model=self.model, on_log=self.on_log
                    )
                except Exception as e:
                    self.on_log(f"[memory] 保存历史失败: {e}")
        return answer

    def _reset_stats(self):
        for k in self.stats:
            self.stats[k] = 0

    def _record_usage(self, resp):
        usage = getattr(resp, "usage", None)
        if usage is None:
            return
        try:
            pt = int(getattr(usage, "prompt_tokens", 0) or 0)
            ct = int(getattr(usage, "completion_tokens", 0) or 0)
            tt = int(getattr(usage, "total_tokens", 0) or 0) or (pt + ct)
        except Exception:
            return
        self.stats["prompt_tokens"] += pt
        self.stats["completion_tokens"] += ct
        self.stats["total_tokens"] += tt

    def request_steer(self, text):
        """Ask the running task to yield to a new user instruction."""
        self._steer_note = text or "用户发送了新指令"
        self.steer_event.set()

    def progress_summary(self):
        lines = [f"原任务：{self._task or '（空）'}"]
        if self._actions:
            lines.append("已执行的动作：")
            lines.extend("- " + a for a in self._actions[-12:])
        if self._last_tool:
            lines.append("最近一次工具结果（截断）：" + self._last_tool[:800])
        lines.append("状态：被用户的新指令打断，尚未完成。")
        return "\n".join(lines)

    def _steered_answer(self):
        note = "【原任务被打断】"
        if self._actions:
            note += "已执行：" + "；".join(self._actions[-6:]) + "。"
        note += "未给出最终答案。"
        return note

    def _finish_steered(self):
        return self._finish(self._steered_answer())

    def _estimate_tokens(self, messages):
        total = 0
        for m in messages:
            content = m.get("content")
            if isinstance(content, str):
                total += estimate_text_tokens(content)
            elif isinstance(content, list):
                for part in content:
                    if not isinstance(part, dict):
                        continue
                    if part.get("type") == "text":
                        total += estimate_text_tokens(part.get("text") or "")
                    elif part.get("type") == "image_url":
                        total += 1500
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                total += (
                    4
                    + estimate_text_tokens(fn.get("name") or "")
                    + estimate_text_tokens(fn.get("arguments") or "")
                )
            total += 4
        return total

    def _tool_schema_tokens(self):
        if self._tool_tokens is None:
            self._tool_tokens = estimate_text_tokens(
                json.dumps(TOOL_SCHEMAS, ensure_ascii=False)
            )
        return self._tool_tokens

    def _build_request(self, messages):
        request_messages = list(messages)
        if self.allow_gui:
            try:
                shot_abs, _shot_rel = grab_screenshot(self.sandbox)
                self.on_screenshot(shot_abs)
                b64 = _image_b64(shot_abs)
                request_messages = request_messages + [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "当前屏幕截图："},
                            {
                                "type": "image_url",
                                "image_url": {
                                    "url": "data:image/png;base64," + b64
                                },
                            },
                        ],
                    }
                ]
            except Exception as e:
                self.on_log(f"[agent] 截图失败: {e}")
        return request_messages

    def _compress_context(self, messages, task, keep_units=None):
        if keep_units is None:
            keep_units = self.context_keep_steps
        try:
            keep_units = max(1, int(keep_units))
        except Exception:
            keep_units = 8
        if len(messages) <= 3:
            return messages
        system = messages[0] if messages and messages[0].get("role") == "system" else None
        rest = messages[1:] if system is not None else list(messages)
        existing_summary = ""
        kept = []
        for m in rest:
            c = m.get("content")
            if (
                m.get("role") == "system"
                and isinstance(c, str)
                and c.startswith("[较早上下文压缩摘要]")
            ):
                existing_summary = c.replace("[较早上下文压缩摘要]", "", 1).strip()
                continue
            kept.append(m)
        units = _group_units(kept)
        if len(units) <= keep_units:
            return messages
        old_units = units[:-keep_units]
        recent_units = units[-keep_units:]
        recent_messages = [m for unit in recent_units for m in unit]
        records = "\n".join(
            _brief_message(m) for unit in old_units for m in unit
        )[-12000:]
        summary = ""
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": "你是上下文压缩器，只输出摘要正文。"},
                    {
                        "role": "user",
                        "content": (
                            f"原始任务：{task}\n\n"
                            f"已有较早摘要（可能为空）：{existing_summary or '（空）'}\n\n"
                            f"较早的执行记录：\n{records}\n\n"
                            "请把以上记录合并压缩成简洁中文摘要，保留：已完成的操作、关键文件路径、"
                            "重要输出数据或事实、当前进度、未完成事项。不要编造，不超过 800 字。"
                        ),
                    },
                ],
                temperature=0.2,
                max_tokens=1000,
            )
            summary = (resp.choices[0].message.content or "").strip()[:2000]
        except Exception as e:
            self.on_log(f"[context] 模型压缩失败，使用规则摘要：{e}")
        if not summary:
            fallback = "\n".join(
                _brief_message(m, 200) for unit in old_units for m in unit
            )
            summary = ((existing_summary + "\n" if existing_summary else "") + fallback)[-1500:]
        new_messages = []
        if system is not None:
            new_messages.append(system)
        if summary:
            new_messages.append(
                {"role": "system", "content": "[较早上下文压缩摘要]\n" + summary}
            )
        new_messages.extend(recent_messages)
        self.on_log(
            f"[context] 已将 {len(old_units)} 个较早步骤压缩为摘要（{len(summary)} 字），保留最近 {len(recent_units)} 步"
        )
        return new_messages

    def _truncate_tail(self, messages, max_chars=12000):
        out = list(messages)
        total = sum(
            len(m.get("content") if isinstance(m.get("content"), str) else "")
            for m in out
        )
        while total > max_chars and len(out) > 2:
            m = out.pop(1)
            c = m.get("content") if isinstance(m.get("content"), str) else ""
            total -= len(c)
        return out

    def _prepare_messages(self, messages, task, extra_tokens=0):
        request_messages = self._build_request(messages)
        est = self._estimate_tokens(request_messages) + extra_tokens
        threshold = int(self.context_limit * self.context_ratio)
        if est > threshold:
            self.on_log(
                f"[context] 估算 {est} tokens 超过阈值（{threshold}），压缩较早上下文…"
            )
            messages = self._compress_context(
                messages, task, keep_units=self.context_keep_steps
            )
            request_messages = self._build_request(messages)
            est = self._estimate_tokens(request_messages) + extra_tokens
        self.on_context(est, self.context_limit)
        return messages, request_messages, est

    # -------------------------------------------------------------- codeact
    def _make_codeact_namespace(self):
        agent = self

        def call_tool(name, **kwargs):
            if agent.stop_event.is_set():
                raise _RunAborted("stopped")
            if agent.steer_event.is_set():
                raise _RunAborted("steered")
            detail = ""
            for k in ("command", "path", "text", "title", "key", "target", "answer"):
                if kwargs.get(k):
                    detail = str(kwargs.get(k)).replace("\n", " ")[:100]
                    break
            agent._actions.append(f"{name}({detail})" if detail else f"{name}()")
            agent.used_tools.add(name)
            if name in ("write_file", "make_dir", "delete_path") and kwargs.get("path") is not None:
                agent.touched_files.add(str(kwargs.get("path")))
            result = dispatch(name, kwargs, agent.sandbox, agent.allow_gui, agent._abort_flag)
            if not isinstance(result, dict):
                result = {"ok": True, "result": result}
            if agent.stop_event.is_set():
                raise _RunAborted("stopped")
            if agent.steer_event.is_set():
                raise _RunAborted("steered")
            if not result.get("ok"):
                err = result.get("error") or "tool failed"
                agent._last_tool = f"{name} error: {err}"[:1200]
                raise RuntimeError(str(err))
            agent._last_tool = json.dumps(result, ensure_ascii=False)[:1200]
            return result.get("result")

        def run_shell(command, timeout=60):
            return call_tool("run_shell", command=command, timeout=timeout)

        def list_dir(path="."):
            return call_tool("list_dir", path=path)

        def read_file(path, max_chars=20000):
            return call_tool("read_file", path=path, max_chars=max_chars)

        def write_file(path, content, append=False):
            return call_tool("write_file", path=path, content=content, append=append)

        def make_dir(path):
            return call_tool("make_dir", path=path)

        def delete_path(path):
            return call_tool("delete_path", path=path)

        def screenshot():
            return call_tool("screenshot")

        def click(x, y, button="left", double=False):
            return call_tool("click", x=x, y=y, button=button, double=double)

        def move_mouse(x, y, duration=0.2):
            return call_tool("move_mouse", x=x, y=y, duration=duration)

        def drag(x1, y1, x2, y2, duration=0.5):
            return call_tool("drag", x1=x1, y1=y1, x2=x2, y2=y2, duration=duration)

        def type_text(text):
            return call_tool("type_text", text=text)

        def press_key(key):
            return call_tool("press_key", key=key)

        def hotkey(keys):
            return call_tool("hotkey", keys=keys)

        def scroll(amount):
            return call_tool("scroll", amount=amount)

        def open_app(target):
            return call_tool("open_app", target=target)

        def list_windows():
            return call_tool("list_windows")

        def activate_window(title):
            return call_tool("activate_window", title=title)

        def clipboard_get():
            return call_tool("clipboard_get")

        def clipboard_set(text):
            return call_tool("clipboard_set", text=text)

        def wait(seconds):
            return call_tool("wait", seconds=seconds)

        def screen_info():
            return call_tool("screen_info")

        def finished(answer=""):
            raise _CodeFinished(str(answer))

        ns = {"__name__": "__codeact__"}
        ns.update(
            {
                "run_shell": run_shell,
                "list_dir": list_dir,
                "read_file": read_file,
                "write_file": write_file,
                "make_dir": make_dir,
                "delete_path": delete_path,
                "screenshot": screenshot,
                "click": click,
                "move_mouse": move_mouse,
                "drag": drag,
                "type_text": type_text,
                "press_key": press_key,
                "hotkey": hotkey,
                "scroll": scroll,
                "open_app": open_app,
                "list_windows": list_windows,
                "activate_window": activate_window,
                "clipboard_get": clipboard_get,
                "clipboard_set": clipboard_set,
                "wait": wait,
                "screen_info": screen_info,
                "finished": finished,
            }
        )
        return ns

    def _exec_code(self, code, ns, timeout=120):
        """Execute one CodeAct block, capturing print output and last expression."""
        buf = io.StringIO()

        def _print(*args, sep=" ", end="\n", file=None, flush=False):
            target = file if file is not None else buf
            target.write(sep.join(str(a) for a in args) + end)
            if flush and hasattr(target, "flush"):
                try:
                    target.flush()
                except Exception:
                    pass

        ns["print"] = _print
        holder = {}

        def runner():
            try:
                tree = ast.parse(code, filename="<codeact>", mode="exec")
                last_expr = None
                if tree.body and isinstance(tree.body[-1], ast.Expr):
                    last_expr = tree.body.pop()
                if tree.body:
                    exec(compile(tree, "<codeact>", "exec"), ns, ns)
                value = None
                if last_expr is not None:
                    expr = ast.Expression(last_expr.value)
                    ast.fix_missing_locations(expr)
                    value = eval(compile(expr, "<codeact>", "eval"), ns, ns)
                holder["kind"] = "ok"
                holder["value"] = value
            except _CodeFinished as e:
                holder["kind"] = "finished"
                holder["answer"] = e.answer
            except _RunAborted as e:
                holder["kind"] = e.reason if e.reason in ("stopped", "steered") else "stopped"
            except BaseException:
                try:
                    buf.write(traceback.format_exc())
                except Exception:
                    pass
                holder["kind"] = "ok"
                holder["value"] = None

        th = threading.Thread(target=runner, daemon=True)
        th.start()
        th.join(timeout)
        if th.is_alive():
            return {"kind": "timeout", "output": buf.getvalue()[-8000:]}

        out = buf.getvalue()
        kind = holder.get("kind", "ok")
        if kind == "finished":
            return {
                "kind": "finished",
                "answer": holder.get("answer", ""),
                "output": out[-8000:],
            }
        if kind in ("stopped", "steered"):
            return {"kind": kind, "output": out[-8000:]}
        value = holder.get("value")
        if value is not None:
            sep = "\n" if out and not out.endswith("\n") else ""
            out = out + sep + repr(value)
        if not out.strip():
            out = "(无输出)"
        return {"kind": "ok", "output": out[-8000:]}

    def _run_codeact(self, task):
        self._task = task
        self._actions = []
        self.used_tools = set()
        self.touched_files = set()
        self._last_tool = ""
        self.on_log(
            f"[agent] 沙箱：{self.sandbox.root}  模型：{self.model}  模式：CodeAct  "
            f"GUI：{'开启' if self.allow_gui else '关闭'}"
        )
        messages = [
            {"role": "system", "content": self._system_prompt()},
            {"role": "user", "content": task},
        ]
        ns = self._make_codeact_namespace()
        started = time.time()
        answer = ""
        try:
            for step in range(1, self.max_steps + 1):
                if self.stop_event.is_set():
                    answer = "已停止"
                    break
                if self.steer_event.is_set():
                    answer = self._steered_answer()
                    break
                if time.time() - started > 900:
                    answer = "超时：任务超过 15 分钟"
                    break
                self.stats["steps"] = step
                messages, request_messages, est = self._prepare_messages(
                    messages, task, extra_tokens=0
                )
                resp = None
                for attempt in range(3):
                    self.stats["model_calls"] += 1
                    try:
                        resp = self.client.chat.completions.create(
                            model=self.model,
                            messages=request_messages,
                            temperature=0.3,
                            max_tokens=4096,
                        )
                        break
                    except Exception as e:
                        if _is_context_error(e) and attempt < 2:
                            self.on_log(
                                "[context] 模型报告上下文超限，压缩较早上下文后重试…"
                            )
                            messages = self._compress_context(
                                messages,
                                task,
                                keep_units=max(2, self.context_keep_steps // 2),
                            )
                            request_messages = self._build_request(messages)
                            continue
                        raise
                if resp is None:
                    raise RuntimeError("模型调用失败")
                self._record_usage(resp)
                if self.stop_event.is_set():
                    answer = "已停止"
                    break
                if self.steer_event.is_set():
                    answer = self._steered_answer()
                    break
                try:
                    content = (resp.choices[0].message.content or "").strip()
                except Exception:
                    content = ""
                if not content:
                    self.on_log("[agent] 模型空回复")
                    answer = "模型空回复"
                    break
                code = extract_code_block(content)
                if code is None:
                    self.on_log("[agent] 模型直接给出文本回答（未执行代码）")
                    answer = content
                    break
                messages.append({"role": "assistant", "content": content})
                line_count = code.count("\n") + 1
                self.on_log(f"[codeact] 执行代码块（{line_count} 行）")
                result = self._exec_code(code, ns, timeout=120)
                if self.stop_event.is_set():
                    answer = "已停止"
                    break
                if self.steer_event.is_set():
                    answer = self._steered_answer()
                    break
                kind = result.get("kind")
                if kind == "finished":
                    answer = str(result.get("answer") or "")
                    break
                if kind == "steered":
                    answer = self._steered_answer()
                    break
                if kind == "stopped":
                    answer = "已停止"
                    break
                if kind == "timeout":
                    self.on_log("[codeact] 代码块执行超时（120s）")
                    answer = "代码块执行超时（>120s），任务未完成"
                    break
                obs = result.get("output") or "(无输出)"
                self.on_log("[codeact] 结果: " + obs.replace("\n", " ")[:300])
                messages.append({"role": "user", "content": "执行结果：\n" + obs})
            else:
                answer = f"达到最大步数 {self.max_steps}，任务未完成"
            return self._finish(answer)
        finally:
            self.on_log(
                f"[agent] 结束：步数 {self.stats['steps']}，模型调用 {self.stats['model_calls']}，tokens {self.stats['total_tokens']}"
            )

    # ------------------------------------------------------- function-calling
    @staticmethod
    def _tc_to_dict(tc, step, index):
        fn = getattr(tc, "function", None)
        name = getattr(fn, "name", None) if fn is not None else None
        args = getattr(fn, "arguments", None) if fn is not None else None
        tc_id = getattr(tc, "id", None) or f"call_{step}_{index}"
        return {
            "id": tc_id,
            "type": "function",
            "function": {
                "name": str(name or ""),
                "arguments": args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False),
            },
        }

    def _run_tools(self, task):
        self._task = task
        self._actions = []
        self.used_tools = set()
        self.touched_files = set()
        self._last_tool = ""
        self.on_log(
            f"[agent] 沙箱：{self.sandbox.root}  模型：{self.model}  模式：工具调用  "
            f"GUI：{'开启' if self.allow_gui else '关闭'}"
        )
        messages = [
            {"role": "system", "content": self._system_prompt()},
            {"role": "user", "content": task},
        ]
        started = time.time()
        answer = ""
        try:
            for step in range(1, self.max_steps + 1):
                if self.stop_event.is_set():
                    answer = "已停止"
                    break
                if self.steer_event.is_set():
                    answer = self._steered_answer()
                    break
                if time.time() - started > 900:
                    answer = "超时：任务超过 15 分钟"
                    break
                self.stats["steps"] = step
                extra = self._tool_schema_tokens() + 500
                messages, request_messages, est = self._prepare_messages(
                    messages, task, extra_tokens=extra
                )
                resp = None
                for attempt in range(3):
                    self.stats["model_calls"] += 1
                    try:
                        resp = self.client.chat.completions.create(
                            model=self.model,
                            messages=request_messages,
                            tools=TOOL_SCHEMAS,
                            tool_choice="auto",
                            temperature=0.3,
                            max_tokens=4096,
                        )
                        break
                    except Exception as e:
                        if _is_context_error(e) and attempt < 2:
                            self.on_log(
                                "[context] 模型报告上下文超限，压缩较早上下文后重试…"
                            )
                            messages = self._compress_context(
                                messages,
                                task,
                                keep_units=max(2, self.context_keep_steps // 2),
                            )
                            request_messages = self._build_request(messages)
                            continue
                        raise
                if resp is None:
                    raise RuntimeError("模型调用失败")
                self._record_usage(resp)
                if self.stop_event.is_set():
                    answer = "已停止"
                    break
                if self.steer_event.is_set():
                    answer = self._steered_answer()
                    break
                try:
                    msg = resp.choices[0].message
                except Exception:
                    msg = None
                if msg is None:
                    self.on_log("[agent] 模型空回复")
                    answer = "模型空回复"
                    break
                content = getattr(msg, "content", None) or ""
                if isinstance(content, list):
                    content = "".join(
                        str(p.get("text") or "")
                        for p in content
                        if isinstance(p, dict)
                    )
                raw_tool_calls = getattr(msg, "tool_calls", None) or []
                assistant_entry = {"role": "assistant", "content": content}
                if raw_tool_calls:
                    tc_dicts = [
                        self._tc_to_dict(tc, step, i)
                        for i, tc in enumerate(raw_tool_calls)
                    ]
                    assistant_entry["tool_calls"] = tc_dicts
                messages.append(assistant_entry)

                if not raw_tool_calls:
                    self.on_log("[agent] 模型直接给出文本回答")
                    answer = content.strip() or "模型空回复"
                    break

                interrupted = False
                got_finished = False
                for i, tc_dict in enumerate(assistant_entry.get("tool_calls") or []):
                    name = tc_dict["function"]["name"]
                    raw_args = tc_dict["function"]["arguments"]
                    try:
                        args = json.loads(raw_args) if raw_args else {}
                        if not isinstance(args, dict):
                            raise ValueError("参数必须是 JSON 对象")
                    except Exception as e:
                        args = None
                        result = {"ok": False, "error": f"参数不是合法 JSON: {e}"}
                    if args is not None:
                        if name == "finished":
                            answer = str(args.get("answer") or "")
                            got_finished = True
                            result = {"ok": True, "result": {"answer": answer}}
                            self._actions.append("finished()")
                        else:
                            self._actions.append(f"{name}({str(args)[:100]})")
                            self.on_log(f"[tools] {name}({str(args)[:200]})")
                            if name in TOOL_NAMES:
                                self.used_tools.add(name)
                            if name in ("write_file", "make_dir", "delete_path") and args.get("path") is not None:
                                self.touched_files.add(str(args.get("path")))
                            result = dispatch(
                                name, args, self.sandbox, self.allow_gui, self._abort_flag
                            )
                    payload = json.dumps(result, ensure_ascii=False)
                    self._last_tool = payload[:1200]
                    if name != "finished":
                        self.on_log("[tools] 结果: " + payload.replace("\n", " ")[:300])
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc_dict["id"],
                            "content": payload,
                        }
                    )
                    if self.stop_event.is_set() or self.steer_event.is_set():
                        interrupted = True
                        break
                if got_finished:
                    break
                if interrupted:
                    if self.steer_event.is_set():
                        answer = self._steered_answer()
                    else:
                        answer = "已停止"
                    break
            else:
                answer = f"达到最大步数 {self.max_steps}，任务未完成"
            return self._finish(answer)
        finally:
            self.on_log(
                f"[agent] 结束：步数 {self.stats['steps']}，模型调用 {self.stats['model_calls']}，tokens {self.stats['total_tokens']}"
            )

    def run(self, task):
        self._reset_stats()
        self.transcript = []
        self.answer = ""
        task = str(task or "").strip()
        if self.execution_mode == "tools":
            return self._run_tools(task)
        return self._run_codeact(task)
