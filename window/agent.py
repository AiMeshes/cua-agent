"""Agent loop for the Windows CUA client (OpenAI-compatible function calling)."""
import base64
import json
import os
import sys
import threading
import time

from PIL import Image
from openai import OpenAI

from .sandbox import Sandbox
from .tools import GUI_TOOL_NAMES, TOOL_SCHEMAS, dispatch, grab_screenshot


def load_config(explicit: str | None = None) -> dict:
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        explicit,
        os.environ.get("CUA_WINDOW_CONFIG"),
    ]
    if getattr(sys, "frozen", False):
        candidates.append(
            os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "config.json")
        )
    candidates += [
        os.path.join(here, "config.json"),
        os.path.join(here, "..", "config.json"),
    ]
    for path in candidates:
        if path and os.path.isfile(path):
            with open(path, encoding="utf-8") as f:
                cfg = json.load(f)
            if cfg.get("api_base") and cfg.get("api_key") and cfg.get("api_model"):
                return cfg
    raise FileNotFoundError(
        "未找到有效配置：需要包含 api_base / api_key / api_model 的 config.json"
    )


def _image_b64(path: str, max_side: int = 1280) -> str:
    img = Image.open(path)
    if max(img.size) > max_side:
        img.thumbnail((max_side, max_side))
    import io

    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("utf-8")


def estimate_text_tokens(text: str) -> int:
    """Rough token estimate: ASCII ~4 chars/token, CJK ~0.9 tokens/char."""
    if not text:
        return 0
    ascii_chars = sum(1 for c in text if ord(c) < 128)
    other = len(text) - ascii_chars
    return int(ascii_chars / 4) + int(other * 0.9) + 1


class _AbortFlag:
    """Duck-typed stop_event: true when any wrapped event is set."""

    def __init__(self, *events):
        self._events = events

    def is_set(self) -> bool:
        return any(e.is_set() for e in self._events)


class WindowsAgent:
    def __init__(
        self,
        config: dict,
        sandbox: Sandbox,
        allow_gui: bool = False,
        max_steps: int = 30,
        on_log=None,
        on_screenshot=None,
        stop_event: threading.Event | None = None,
        memory=None,
        on_context=None,
        steer_context: str = "",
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
        except (TypeError, ValueError):
            self.context_limit = 128000
        try:
            self.context_ratio = float(
                config.get("context_compress_ratio") or 0.75
            )
        except (TypeError, ValueError):
            self.context_ratio = 0.75
        if not (0.1 <= self.context_ratio <= 0.98):
            self.context_ratio = 0.75
        try:
            self.context_keep_steps = int(config.get("context_keep_steps") or 6)
        except (TypeError, ValueError):
            self.context_keep_steps = 6
        self.sandbox = sandbox
        self.allow_gui = allow_gui
        self.max_steps = max_steps
        self.on_log = on_log or (lambda msg: None)
        self.on_screenshot = on_screenshot or (lambda path: None)
        self.on_context = on_context or (lambda tokens, limit: None)
        self.stop_event = stop_event or threading.Event()
        # ---- steering（新指令打断原任务） ----
        self.steer_event = threading.Event()
        self._steer_note = ""
        self._abort_flag = _AbortFlag(self.stop_event, self.steer_event)
        self.extra_context = (steer_context or "").strip()
        self._actions = []
        self._last_tool = ""
        self.transcript = []
        self.answer = ""
        self.model = config.get("api_model")
        session = os.environ.get("OPENCODE_SESSION") or (
            "ses_win_" + os.urandom(12).hex()
        )
        self.client = OpenAI(
            base_url=config["api_base"],
            api_key=config["api_key"],
            timeout=180.0,
            max_retries=1,
            default_headers={
                "User-Agent": "cua-windows/1.0",
                "x-opencode-session": session,
            },
        )

    def _system_prompt(self) -> str:
        gui = (
            "已启用 GUI 工具：截图、点击、移动鼠标、拖拽、输入文本、按键、滚动、"
            "打开程序、列出/激活窗口、读写剪贴板。它们操作真实桌面，每轮会自动"
            "附带当前屏幕截图；坐标使用截图像素。附带的图片就是当前屏幕，直接"
            "观察图片作答，不要用 PowerShell 或文件工具去分析截图文件本身。"
            if self.allow_gui
            else "GUI 工具未启用，只能使用沙箱内的命令和文件工具。"
        )
        prompt = (
            "你是一个运行在 Windows 本机的 CUA 智能体，通过工具自主完成任务。\n"
            f"沙箱根目录：{self.sandbox.root}\n\n"
            "## 工作方式\n"
            "- 所有文件工具的相对路径都相对沙箱根目录；不要尝试访问沙箱外路径。\n"
            "- 优先用 run_powershell 完成操作；命令在沙箱目录执行，默认 60 秒超时，"
            "有内存和进程数量限制。\n"
            "- 不要尝试提权、修改系统设置、安装系统服务或访问用户隐私目录。\n"
            f"- {gui}\n"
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
                + self.extra_context
                + "\n以上是用户发送新指令前原任务的进展；请在此基础上完成当前新指令，避免重复已完成的操作。\n"
            )
        history = (
            self.memory.render()
            if self.memory is not None and getattr(self.memory, "enabled", False)
            else ""
        )
        if history:
            prompt += (
                "\n## 会话历史（跨任务记忆）\n"
                + history
                + "\n你可以利用这些历史继续用户的后续任务；需要细节时用文件工具查看沙箱内容。\n"
            )
        return prompt

    def _finish(self, answer: str) -> str:
        self.answer = answer
        if (
            self.memory is not None
            and getattr(self.memory, "enabled", False)
            and self._task
        ):
            try:
                self.memory.add(
                    self._task,
                    answer,
                    sorted(self.touched_files),
                    sorted(self.used_tools),
                )
                self.memory.maybe_compact(self.client, self.model, self.on_log)
            except Exception as e:  # noqa: BLE001
                self.on_log(f"[memory] 保存历史失败: {e}")
        return answer

    # ---- steering --------------------------------------------------
    def request_steer(self, text: str = ""):
        """Ask the running task to yield to a new user instruction."""
        self._steer_note = text or "用户发送了新指令"
        self.steer_event.set()

    def progress_summary(self) -> str:
        lines = [f"原任务：{self._task or '（空）'}"]
        if self._actions:
            lines.append("已执行的动作：")
            lines.extend("- " + a for a in self._actions[-12:])
        if self._last_tool:
            lines.append("最近一次工具结果（截断）：" + self._last_tool[:800])
        lines.append("状态：被用户的新指令打断，尚未完成。")
        return "\n".join(lines)

    def _finish_steered(self) -> str:
        note = "【原任务被打断】"
        if self._actions:
            note += "已执行：" + "；".join(self._actions[-6:]) + "。"
        note += "未给出最终答案。"
        return self._finish(note)

    # ---- context budget & compression -----------------------------
    def _estimate_tokens(self, messages) -> int:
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
                        total += estimate_text_tokens(part.get("text", ""))
                    elif part.get("type") == "image_url":
                        total += 1500
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                total += (
                    16
                    + estimate_text_tokens(fn.get("name", ""))
                    + estimate_text_tokens(fn.get("arguments", ""))
                )
            total += 4
        return total

    def _tool_schema_tokens(self) -> int:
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
                request_messages = request_messages + [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "当前屏幕截图："},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": "data:image/png;base64,"
                                + _image_b64(shot_abs)
                            },
                        },
                    ],
                }]
            except Exception as e:  # noqa: BLE001
                self.on_log(f"[agent] 截图失败: {e}")
        return request_messages

    @staticmethod
    def _group_units(rest):
        units = []
        i = 0
        while i < len(rest):
            m = rest[i]
            if m.get("role") == "assistant" and m.get("tool_calls"):
                ids = {tc.get("id") for tc in m["tool_calls"]}
                group = [m]
                i += 1
                while (
                    i < len(rest)
                    and rest[i].get("role") == "tool"
                    and rest[i].get("tool_call_id") in ids
                ):
                    group.append(rest[i])
                    i += 1
                units.append(group)
            else:
                units.append([m])
                i += 1
        return units

    @staticmethod
    def _brief_message(m, max_chars: int = 1200) -> str:
        role = m.get("role")
        if role == "assistant":
            text = (m.get("content") or "").strip()
            calls = []
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function") or {}
                args = (fn.get("arguments") or "").strip()
                calls.append(f"{fn.get('name')}({args[:300]})")
            out = (text + " " if text else "") + "调用: " + "; ".join(calls)
        elif role == "tool":
            out = "结果: " + (m.get("content") or "")
        else:
            out = str(m.get("content") or "")
        out = out.replace("\n", " ").strip()
        return out[:max_chars]

    def _compress_context(self, messages, task, keep_units=None):
        """Replace older steps with a summary, keeping recent steps verbatim."""
        keep = self.context_keep_steps if keep_units is None else keep_units
        keep = max(1, int(keep))
        start = 2
        old_summary = ""
        if self._has_summary and len(messages) > 2:
            old_summary = str(messages[2].get("content") or "")
            start = 3
        rest = messages[start:]
        units = self._group_units(rest)
        if len(units) <= keep:
            return messages, False
        old_units = units[:-keep]
        tail_units = units[-keep:]

        lines = []
        for group in old_units:
            for m in group:
                lines.append(self._brief_message(m))
        transcript = "\n".join(lines)
        if len(transcript) > 24000:
            transcript = transcript[-24000:]

        prompt = (
            f"原始任务：{(task or '')[:1000]}\n\n"
            f"已有较早摘要（可能为空）：\n{old_summary[:1500]}\n\n"
            f"较早的执行记录：\n{transcript}\n\n"
            "请把以上记录合并压缩成简洁中文摘要，保留：已完成的操作、关键文件路径、"
            "重要输出数据或事实、当前进度、未完成事项。不要编造，不超过 800 字。"
        )
        summary = ""
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                messages=[
                    {"role": "system", "content": "你是上下文压缩器，只输出摘要正文。"},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.2,
                max_tokens=1000,
            )
            summary = (resp.choices[0].message.content or "").strip()
        except Exception as e:  # noqa: BLE001
            self.on_log(f"[context] 摘要调用失败，改用确定性压缩：{e}")

        if not summary:
            bullets = []
            for group in old_units[-8:]:
                for m in group:
                    if m.get("role") == "tool":
                        bullets.append("- " + self._brief_message(m, 160))
            summary = (
                "（自动截断摘要）\n" + "\n".join(bullets)
            )[:1500] or "较早记录已省略"

        new_messages = [messages[0], messages[1]]
        new_messages.append({
            "role": "user",
            "content": "[较早上下文压缩摘要]\n" + summary,
        })
        for group in tail_units:
            new_messages.extend(group)
        self._has_summary = True
        self.on_log(
            f"[context] 已将 {len(old_units)} 个较早步骤压缩为摘要"
            f"（{len(summary)} 字），保留最近 {len(tail_units)} 步"
        )
        return new_messages, True

    def _truncate_tail(self, messages, max_chars: int = 4000) -> tuple:
        """Cap oversized tool outputs in place when summarising isn't enough."""
        cut = 0
        for m in messages:
            if m.get("role") == "tool":
                content = m.get("content") or ""
                if len(content) > max_chars:
                    m["content"] = (
                        content[:max_chars]
                        + f"\n...[上下文压缩：工具输出由 {len(content)} 字符截断为 {max_chars} 字符]"
                    )
                    cut += 1
        if cut:
            self.on_log(f"[context] 截断 {cut} 条过长的工具输出（上限 {max_chars} 字符）")
        return messages, cut > 0

    @staticmethod
    def _is_context_error(err) -> bool:
        s = str(err).lower()
        keys = (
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
        return any(k in s for k in keys)

    def run(self, task: str) -> str:
        self._task = task
        self.touched_files = set()
        self.used_tools = set()
        self._has_summary = False
        self._actions = []
        self._last_tool = ""
        self.on_log(f"[agent] 沙箱: {self.sandbox.root}")
        self.on_log(f"[agent] 模型: {self.model} | GUI 工具: {self.allow_gui}")
        messages = [
            {"role": "system", "content": self._system_prompt()},
            {"role": "user", "content": task},
        ]
        self.transcript = messages
        started = time.time()
        for step in range(1, self.max_steps + 1):
            if self.stop_event.is_set():
                self.on_log("[agent] 用户停止")
                return self._finish("已停止")
            if self.steer_event.is_set():
                self.on_log("[steer] 收到新指令，原任务让出执行")
                return self._finish_steered()
            if time.time() - started > 15 * 60:
                self.on_log("[agent] 超时：任务超过 15 分钟")
                return self._finish("超时：任务超过 15 分钟")

            threshold = int(self.context_limit * self.context_ratio)
            ctx_retry_used = False
            while True:
                request_messages = self._build_request(messages)
                est = self._estimate_tokens(request_messages) + self._tool_schema_tokens()
                self.on_context(est, self.context_limit)
                if est > threshold:
                    self.on_log(
                        f"[context] 估算 {est} tokens 超过阈值 {threshold}"
                        f"（上限 {self.context_limit}），压缩较早上下文…"
                    )
                    while True:
                        new_messages, compressed = self._compress_context(messages, task)
                        if not compressed:
                            break
                        messages = new_messages
                        self.transcript = messages
                        request_messages = self._build_request(messages)
                        est = (
                            self._estimate_tokens(request_messages)
                            + self._tool_schema_tokens()
                        )
                        self.on_context(est, self.context_limit)
                        if est <= threshold:
                            break
                    # 若压缩摘要后仍超阈值（例如最近步骤里有超大工具输出），截断兜底
                    for cap in (4000, 1500):
                        if est <= threshold:
                            break
                        messages, cut = self._truncate_tail(messages, cap)
                        if cut:
                            self.transcript = messages
                            request_messages = self._build_request(messages)
                            est = (
                                self._estimate_tokens(request_messages)
                                + self._tool_schema_tokens()
                            )
                            self.on_context(est, self.context_limit)
                self.on_log(f"[agent] 第 {step} 步：调用模型…")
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
                except Exception as e:  # noqa: BLE001
                    if not ctx_retry_used and self._is_context_error(e):
                        ctx_retry_used = True
                        self.on_log(
                            f"[context] 接口报告上下文超限，立即压缩后重试：{e}"
                        )
                        new_messages, compressed = self._compress_context(
                            messages, task, keep_units=2
                        )
                        if compressed:
                            messages = new_messages
                            self.transcript = messages
                            continue
                        messages, cut = self._truncate_tail(messages, 2000)
                        if cut:
                            self.transcript = messages
                            request_messages = self._build_request(messages)
                            continue
                    self.on_log(f"[agent] 模型调用失败: {e}")
                    return self._finish(f"模型调用失败: {e}")

            msg = resp.choices[0].message
            if self.stop_event.is_set():
                self.on_log("[agent] 用户停止")
                return self._finish("已停止")
            if self.steer_event.is_set():
                self.on_log("[steer] 收到新指令，原任务让出执行（当前模型回复作废）")
                return self._finish_steered()
            tool_calls = getattr(msg, "tool_calls", None)
            if not tool_calls:
                self.on_log("[agent] 模型直接给出回答（未调用工具）")
                return self._finish((msg.content or "").strip())

            assistant = {
                "role": "assistant",
                "content": msg.content,
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments or "{}",
                        },
                    }
                    for tc in tool_calls
                ],
            }
            messages.append(assistant)
            for tc in tool_calls:
                name = tc.function.name
                try:
                    args = json.loads(tc.function.arguments or "{}")
                except json.JSONDecodeError:
                    args = {}
                preview = {k: (str(v)[:60] + ("…" if len(str(v)) > 60 else ""))
                           for k, v in args.items()}
                self.on_log(f"[tool] {name} {preview}")
                if name == "finished":
                    answer = str(args.get("answer", ""))
                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": json.dumps(
                            {"ok": True, "finished": True}, ensure_ascii=False
                        ),
                    })
                    self.on_log(f"[agent] 完成：{answer}")
                    return self._finish(answer)
                self.used_tools.add(name)
                self._actions.append(f"{name}({str(args)[:100]})")
                if (
                    name in ("write_file", "make_dir", "delete_path")
                    and args.get("path")
                ):
                    self.touched_files.add(str(args["path"]))
                if name in GUI_TOOL_NAMES and not self.allow_gui:
                    result = json.dumps(
                        {"ok": False, "error": "GUI 工具未启用"},
                        ensure_ascii=False,
                    )
                else:
                    result = dispatch(
                        name,
                        args,
                        self.sandbox,
                        self.allow_gui,
                        stop_event=self._abort_flag,
                    )
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": result,
                })
                self.transcript = messages
                try:
                    _parsed = json.loads(result)
                    self._last_tool = json.dumps(
                        _parsed.get("result", _parsed), ensure_ascii=False
                    )[:1200]
                except Exception:
                    self._last_tool = (result or "")[:1200]
                if self.stop_event.is_set():
                    return self._finish("已停止")
                if self.steer_event.is_set():
                    self.on_log("[steer] 收到新指令，原任务让出执行")
                    return self._finish_steered()
        self.on_log(f"[agent] 达到最大步数 {self.max_steps}，任务未完成")
        return self._finish(f"达到最大步数 {self.max_steps}，任务未完成")
