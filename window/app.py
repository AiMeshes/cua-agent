"""Tkinter desktop client for the Windows CUA agent."""
import ctypes
import json
import os
import queue
import sys
import threading
import urllib.request
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

from PIL import Image, ImageTk

from .agent import WindowsAgent, load_config
from .memory import SessionMemory
from .sandbox import Sandbox

DEFAULT_ROOT = os.path.join(os.path.expanduser("~"), "CUA-Sandbox")
# 打包为 exe 后（PyInstaller），配置和记忆放在 exe 同级目录，而不是 _MEIPASS 临时目录
if getattr(sys, "frozen", False):
    HERE = os.path.dirname(os.path.abspath(sys.executable))
else:
    HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
MEMORY_PATH = os.path.join(HERE, "memory", "session.json")


def enable_dpi_awareness():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass


class App:
    DEFAULT_API_BASE = "https://opencode.ai/inference/go/openai/v1"
    FALLBACK_MODELS = [
        "deepseek-v4.1-flash", "kimi-k3", "glm-5.3", "qwen3.8-flash",
        "minimax-m3", "grok-4.7", "hy4-flash", "glm-5.4",
    ]

    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("agent 客户端")
        self.root.geometry("1080x760")
        self.root.minsize(900, 640)
        self.queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker = None
        self.threads = {}
        self._next_tid = 1
        self._group_active = False
        self._merge_results = []
        self._config_prompted = False
        self.sandbox_root = DEFAULT_ROOT
        self.photo = None
        self.voice = None          # VoiceIO instance when 语音模式 is on
        self._voice_ack = True     # say "好的" when a voice utterance arrives
        self._voice_stdout = True  # echo [voice] lines to the terminal when one is attached
        self._term = self._open_terminal()
        self._build()
        self._load_model_label()
        self.refresh_memory()
        self.root.after(120, self._drain)

    # ---- ui ------------------------------------------------------
    def _build(self):
        top = ttk.Frame(self.root, padding=12)
        top.pack(fill="x")

        ttk.Label(top, text="任务（Enter 执行；运行中提交=Steer）").grid(row=0, column=0, sticky="nw", pady=4)
        self.task_text = tk.Text(top, height=3, wrap="word", font=("Microsoft YaHei UI", 10))
        self.task_text.grid(row=0, column=1, columnspan=5, sticky="ew", padx=8)
        self.task_text.bind("<Return>", self._on_task_enter)
        self.task_text.bind("<Shift-Return>", self._on_task_newline)
        top.columnconfigure(1, weight=1)

        ttk.Label(top, text="沙箱").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.root_var = tk.StringVar(value=DEFAULT_ROOT)
        ttk.Entry(top, textvariable=self.root_var, width=60).grid(
            row=1, column=1, sticky="ew", padx=8, pady=(8, 0)
        )
        ttk.Button(top, text="打开", command=self._open_sandbox).grid(
            row=1, column=2, pady=(8, 0)
        )

        self.gui_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            top, text="允许 GUI 工具（默认开启，会操作真实桌面）", variable=self.gui_var
        ).grid(row=1, column=3, padx=8, pady=(8, 0), sticky="w")

        self.steps_var = tk.IntVar(value=30)
        ttk.Label(top, text="最大步数").grid(row=1, column=4, pady=(8, 0), sticky="e")
        ttk.Spinbox(top, from_=5, to=80, width=5, textvariable=self.steps_var).grid(
            row=1, column=5, pady=(8, 0), sticky="w"
        )

        self.memory_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            top, text="使用历史记忆", variable=self.memory_var
        ).grid(row=1, column=6, padx=8, pady=(8, 0), sticky="w")

        bar = ttk.Frame(self.root, padding=(12, 0, 12, 8))
        bar.pack(fill="x")
        self.run_btn = ttk.Button(bar, text="开始执行", command=self.start)
        self.run_btn.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="停止", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=8)
        self.status_var = tk.StringVar(value="待命")
        ttk.Label(bar, textvariable=self.status_var, foreground="#0a6").pack(
            side="left", padx=12
        )
        ttk.Button(bar, text="配置", width=5, command=self._open_config_dialog).pack(
            side="right", padx=(6, 0)
        )
        self.model_var = tk.StringVar(value="")
        self.model_box = ttk.Combobox(
            bar, textvariable=self.model_var, state="readonly",
            width=28, values=[],
        )
        self.model_box.pack(side="right", padx=(0, 4))
        self.model_box.bind("<<ComboboxSelected>>", self._on_model_change)
        ttk.Label(bar, text="模型：", foreground="#666").pack(side="right")
        self.ctx_var = tk.StringVar(value="上下文: -")
        ttk.Label(bar, textvariable=self.ctx_var, foreground="#666").pack(
            side="right", padx=8
        )

        # ---- voice row -------------------------------------------------
        vbar = ttk.Frame(self.root, padding=(12, 0, 12, 8))
        vbar.pack(fill="x")
        self.voice_var = tk.BooleanVar(value=False)
        ttk.Checkbutton(
            vbar, text="语音模式（麦克风输入 + 语音播报；运行中说话=插话打断）",
            variable=self.voice_var, command=self._toggle_voice,
        ).pack(side="left")
        self.barge_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            vbar, text="语音打断（说话即停播报，建议戴耳机）",
            variable=self.barge_var, command=self._update_voice_opts,
        ).pack(side="left", padx=(10, 0))
        self.hush_btn = ttk.Button(vbar, text="静音", width=6, command=self._hush)
        self.hush_btn.pack(side="left", padx=(10, 0))
        self.voice_state_var = tk.StringVar(value="语音未开启")
        ttk.Label(
            vbar, textvariable=self.voice_state_var, foreground="#06c"
        ).pack(side="left", padx=10)

        body = ttk.PanedWindow(self.root, orient="horizontal")
        body.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        self.body = body

        left = ttk.Frame(body)
        body.add(left, weight=1)
        ttk.Label(left, text="运行日志").pack(anchor="w")
        self.log = scrolledtext.ScrolledText(
            left, height=16, font=("Consolas", 9), state="disabled", wrap="word"
        )
        self.log.pack(fill="both", expand=True)

        right = ttk.Frame(body)
        body.add(right, weight=1)
        self.right_nb = ttk.Notebook(right)
        self.right_nb.pack(fill="both", expand=True)

        shot_tab = ttk.Frame(self.right_nb)
        self.right_nb.add(shot_tab, text="屏幕截图")
        self.preview = ttk.Label(
            shot_tab,
            text="启用 GUI 工具后显示屏幕截图",
            anchor="center",
            background="#111",
            foreground="#aaa",
        )
        self.preview.pack(fill="both", expand=True)
        self.last_shot_path = None
        self._resize_job = None
        self.preview.bind("<Configure>", self._on_preview_resize)

        mem_tab = ttk.Frame(self.right_nb)
        self.right_nb.add(mem_tab, text="历史记忆")
        mem_bar = ttk.Frame(mem_tab)
        mem_bar.pack(fill="x")
        self.mem_count = tk.StringVar(value="")
        ttk.Label(mem_bar, textvariable=self.mem_count).pack(side="left")
        ttk.Button(mem_bar, text="清空记忆", command=self.clear_memory).pack(
            side="right"
        )
        ttk.Button(mem_bar, text="刷新", command=self.refresh_memory).pack(
            side="right", padx=6
        )
        self.mem_text = scrolledtext.ScrolledText(
            mem_tab,
            height=10,
            wrap="word",
            font=("Microsoft YaHei UI", 9),
            state="disabled",
        )
        self.mem_text.pack(fill="both", expand=True, pady=(6, 0))

        bottom = ttk.Frame(self.root, padding=12)
        bottom.pack(fill="x")
        ttk.Label(
            bottom,
            text=(
                "说明：命令与文件工具只在沙箱目录内执行；GUI 工具默认开启、会操作真实桌面。"
                "紧急停止：把鼠标移到屏幕左上角可触发 pyautogui 保护，或点“停止”。"
                "进程级沙箱不是虚拟机，请勿用于不受信任的代码。"
            ),
            foreground="#666",
        ).pack(anchor="w")

    def _load_model_label(self):
        self._model_meta = {}
        try:
            cfg = load_config(CONFIG_PATH)
            cur = cfg.get("api_model") or ""
            self.model_var.set(cur)
            self.model_box.configure(values=[cur])
        except Exception as e:  # noqa: BLE001
            self.model_var.set("")
            self._log(f"[ui] 配置错误：{e}")
            self._log(
                "[ui] 请点击右上角「配置」填写 API Base / API Key / 模型"
                "（或把 config.json 放到程序同目录）"
            )
            self.root.after(400, self._prompt_config_once)
            return
        # 没有本地 config.json 时用的是内置默认配置：自动写出一份，便于后续切换模型/修改
        if not os.path.isfile(CONFIG_PATH):
            try:
                parent = os.path.dirname(CONFIG_PATH)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=4)
                self._log(f"[ui] 未找到 config.json，已使用内置默认配置并生成：{CONFIG_PATH}")
            except Exception as e:  # noqa: BLE001
                self._log(f"[ui] 使用内置默认配置（写入 config.json 失败：{e}）")
        threading.Thread(
            target=self._fetch_models, args=(cfg, cur), daemon=True
        ).start()

    def _prompt_config_once(self):
        if self._config_prompted:
            return
        self._config_prompted = True
        self._open_config_dialog()

    def _request_models(self, base, key):
        """Return (model_ids, meta) for chat+tools models at {base}/models."""
        models = []
        meta = {}
        try:
            req = urllib.request.Request(
                str(base).rstrip("/") + "/models",
                headers={
                    "Authorization": "Bearer " + str(key),
                    "User-Agent": "cua-windows/1.0",
                },
            )
            with urllib.request.urlopen(req, timeout=15) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
            items = data.get("data", data) if isinstance(data, dict) else data
            for m in items:
                if not isinstance(m, dict):
                    continue
                if m.get("type") not in (None, "chat"):
                    continue
                caps = (m.get("capabilities") or {}).get("tools") or {}
                if caps.get("supported") is False:
                    continue
                mid = m.get("id")
                if not mid:
                    continue
                mods = (m.get("modalities") or {}).get("input") or []
                vision = any(str(x).startswith("image") for x in mods)
                meta[mid] = {"vision": vision}
                models.append(mid)
        except Exception:
            pass
        return models, meta

    def _fetch_models(self, cfg, cur):
        """后台从 {api_base}/models 拉取当前订阅可用的 chat 模型列表。"""
        models, meta = self._request_models(cfg.get("api_base", ""), cfg.get("api_key", ""))
        if not models:
            self.queue.put(("log", "[ui] 获取模型列表失败，使用内置列表"))
            for m in self.FALLBACK_MODELS:
                meta.setdefault(m, {})
            models = list(self.FALLBACK_MODELS)
        if cur and cur not in models:
            models.insert(0, cur)
        self.queue.put(("models", (models, meta)))

    def _open_config_dialog(self):
        """首次运行/手动配置：填写 API Base / API Key / 模型并写入 config.json。"""
        cur_cfg = {}
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cur_cfg = json.load(f)
        except Exception:
            pass
        dlg = tk.Toplevel(self.root)
        dlg.title("配置模型服务")
        dlg.transient(self.root)
        try:
            dlg.grab_set()
        except Exception:
            pass
        dlg.resizable(False, False)
        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)

        base_var = tk.StringVar(value=cur_cfg.get("api_base") or self.DEFAULT_API_BASE)
        key_var = tk.StringVar(value=cur_cfg.get("api_key") or "")
        model_var = tk.StringVar(value=cur_cfg.get("api_model") or self.FALLBACK_MODELS[0])

        ttk.Label(frm, text="API Base").grid(row=0, column=0, sticky="w", pady=4)
        ttk.Entry(frm, textvariable=base_var, width=56).grid(
            row=0, column=1, sticky="ew", padx=(8, 0), pady=4
        )
        ttk.Label(frm, text="API Key").grid(row=1, column=0, sticky="w", pady=4)
        ttk.Entry(frm, textvariable=key_var, width=56, show="*").grid(
            row=1, column=1, sticky="ew", padx=(8, 0), pady=4
        )
        ttk.Label(frm, text="模型").grid(row=2, column=0, sticky="w", pady=4)
        values = list(self.model_box.cget("values") or [])
        if len(values) <= 1:
            values = list(self.FALLBACK_MODELS)
        model_box = ttk.Combobox(
            frm, textvariable=model_var, values=values, width=54
        )
        model_box.grid(row=2, column=1, sticky="ew", padx=(8, 0), pady=4)
        ttk.Label(
            frm, text="保存位置：" + CONFIG_PATH, foreground="#666"
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        status_var = tk.StringVar(value="")
        ttk.Label(frm, textvariable=status_var, foreground="#0a6").grid(
            row=4, column=0, columnspan=2, sticky="w"
        )

        def fetch_list():
            base = base_var.get().strip()
            key = key_var.get().strip()
            if not base or not key:
                status_var.set("请先填写 API Base 和 API Key")
                return
            status_var.set("正在获取模型列表…")

            def work():
                models, meta = self._request_models(base, key)

                def apply():
                    if not dlg.winfo_exists():
                        return
                    if models:
                        for mid, info in meta.items():
                            self._model_meta[mid] = info
                        model_box.configure(values=models)
                        status_var.set(f"已获取 {len(models)} 个模型")
                    else:
                        status_var.set("获取失败，请检查 Base/Key 或手动输入模型 ID")

                try:
                    dlg.after(0, apply)
                except Exception:
                    pass

            threading.Thread(target=work, daemon=True).start()

        def save():
            base = base_var.get().strip()
            key = key_var.get().strip()
            model = model_var.get().strip()
            if not base or not key or not model:
                status_var.set("API Base / API Key / 模型 都不能为空")
                return
            try:
                cfg = dict(cur_cfg)
                cfg.update({"api_base": base, "api_key": key, "api_model": model})
                if "execution_mode" not in cfg:
                    cfg["execution_mode"] = "codeact"
                parent = os.path.dirname(CONFIG_PATH)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                tmp = CONFIG_PATH + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(cfg, f, ensure_ascii=False, indent=4)
                os.replace(tmp, CONFIG_PATH)
            except Exception as e:  # noqa: BLE001
                status_var.set(f"保存失败：{e}")
                return
            self._config_prompted = True
            self._log(f"[ui] 配置已保存：{model} @ {base}（{CONFIG_PATH}）")
            dlg.destroy()
            self._load_model_label()

        btns = ttk.Frame(frm)
        btns.grid(row=5, column=0, columnspan=2, sticky="e", pady=(10, 0))
        ttk.Button(btns, text="获取模型列表", command=fetch_list).pack(side="left")
        ttk.Button(btns, text="保存", command=save).pack(side="left", padx=8)
        ttk.Button(btns, text="取消", command=dlg.destroy).pack(side="left")
        frm.columnconfigure(1, weight=1)
        try:
            dlg.lift()
            dlg.focus_force()
        except Exception:
            pass

    def _apply_models(self, payload):
        models, meta = payload
        self._model_meta = meta or {}
        self._model_choices = models
        self.model_box.configure(values=models)
        cur = self.model_var.get()
        if cur in models:
            self.model_var.set(cur)

    def _on_model_change(self, _event=None):
        new_model = self.model_var.get().strip()
        if not new_model:
            return
        try:
            with open(CONFIG_PATH, encoding="utf-8") as f:
                cfg = json.load(f)
            cfg["api_model"] = new_model
            tmp = CONFIG_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=4)
            os.replace(tmp, CONFIG_PATH)
        except Exception as e:  # noqa: BLE001
            self._log(f"[ui] 保存模型选择失败：{e}")
            return
        meta = getattr(self, "_model_meta", {}).get(new_model, {})
        tip = "（下个任务生效）"
        if meta.get("vision") is False:
            tip += " 注意：该模型不支持图片输入，建议取消勾选 GUI 工具"
        self._log(f"[ui] 模型已切换为：{new_model} {tip}")

    # ---- actions -------------------------------------------------
    def _open_sandbox(self):
        root = self.root_var.get().strip() or DEFAULT_ROOT
        os.makedirs(root, exist_ok=True)
        os.startfile(root)

    def refresh_memory(self):
        try:
            mem = SessionMemory(MEMORY_PATH, enabled=True)
            text = mem.render() or "（暂无历史记录）"
            extra = "，含较早任务摘要" if mem.summary else ""
            self.mem_count.set(f"共 {len(mem.episodes)} 条记录{extra}")
            self.mem_text.configure(state="normal")
            self.mem_text.delete("1.0", "end")
            self.mem_text.insert("end", text)
            self.mem_text.configure(state="disabled")
        except Exception as e:  # noqa: BLE001
            self._log(f"[memory] 读取历史失败: {e}")

    def clear_memory(self):
        if not messagebox.askyesno("清空记忆", "确定清空所有历史任务记录？"):
            return
        SessionMemory(MEMORY_PATH, enabled=True).clear()
        self.refresh_memory()
        self._log("[memory] 已清空历史记忆")

    # ---- voice -------------------------------------------------------------
    @staticmethod
    def _open_terminal():
        """Return a writable stdout: the launching console, or the parent terminal
        (AttachConsole) for the windowed exe started from cmd/PowerShell."""
        try:
            if sys.stdout is not None:
                return sys.stdout
            if sys.platform == "win32":
                import ctypes
                if ctypes.windll.kernel32.AttachConsole(-1):
                    return open(
                        "CONOUT$", "w", encoding="utf-8", errors="replace", buffering=1
                    )
        except Exception:  # noqa: BLE001
            pass
        return None

    def _term_write(self, text):
        if self._term is None or not self._voice_stdout:
            return
        try:
            self._term.write(str(text) + "\n")
            self._term.flush()
        except Exception:  # noqa: BLE001
            pass

    def _load_cfg_optional(self):
        try:
            return load_config(CONFIG_PATH)
        except Exception:  # noqa: BLE001
            return {}

    def _toggle_voice(self):
        if self.voice_var.get():
            self._start_voice()
        else:
            self._stop_voice()

    def _start_voice(self):
        if self.voice is not None:
            return
        try:
            from .voice import VoiceIO, find_models_dir
        except Exception as e:  # noqa: BLE001
            self._log(f"[voice] 无法加载语音模块：{type(e).__name__}: {e}")
            self.voice_var.set(False)
            self.voice_state_var.set("语音模块不可用")
            return
        try:
            cfg = self._load_cfg_optional()
            models_dir = find_models_dir(HERE, cfg)
            self._voice_ack = bool(cfg.get("voice_ack", True))
            self._voice_stdout = bool(cfg.get("voice_echo_stdout", True))
            self.voice = VoiceIO(
                models_dir,
                on_utterance=lambda t: self.queue.put(("voice_text", t)),
                on_state=lambda s, d="": self.queue.put(("voice_state", (s, d))),
                on_log=lambda m: self.queue.put(("log", "[voice] " + m)),
                tts_voice=str(cfg.get("voice_tts_voice") or "zh-CN-XiaoxiaoNeural"),
                tts_prefer=str(cfg.get("voice_tts_prefer") or "edge"),
                barge_in=bool(self.barge_var.get()),
                echo_factor=float(cfg.get("voice_echo_factor", 0.5)),
                input_device=cfg.get("voice_input_device"),
                output_device=cfg.get("voice_output_device"),
                asr_language=str(cfg.get("voice_asr_language") or "zh"),
            )
            self.voice.start()
            self._log(f"[voice] 语音模式已开启（模型目录：{models_dir}）")
        except Exception as e:  # noqa: BLE001
            self._log(f"[voice] 启动失败：{type(e).__name__}: {e}")
            self.voice = None
            self.voice_var.set(False)
            self.voice_state_var.set("语音启动失败")

    def _stop_voice(self):
        v, self.voice = self.voice, None
        if v is not None:
            try:
                v.stop()
            except Exception:  # noqa: BLE001
                pass
        self.voice_state_var.set("语音未开启")

    def _update_voice_opts(self):
        if self.voice is not None:
            self.voice.barge_in = bool(self.barge_var.get())

    def _hush(self):
        if self.voice is not None:
            self.voice.stop_speaking()
            self._log("[voice] 已静音（停止播报）")

    def _on_voice_text(self, text):
        text = (text or "").strip()
        if not text:
            return
        if self.voice is not None and self._voice_ack:
            self.voice.speak("好的")
        self._submit_task(text)

    def _on_voice_state(self, state, detail=""):
        labels = {
            "loading": "⏳ 加载语音模型…",
            "listening": "🎙 聆听中…",
            "hearing": "👂 听到你说话…",
            "recognizing": "📝 识别中…",
            "speaking": "🔊 播报中…",
            "idle": "语音待命",
        }
        if state == "error":
            self.voice_state_var.set("⚠ 语音错误：" + (detail or ""))
            self._log(f"[voice] 错误：{detail}")
            self.voice_var.set(False)
            self._stop_voice()
            return
        self.voice_state_var.set(labels.get(state, state) + (f" {detail}" if detail else ""))

    def _speak_results(self, results):
        v = self.voice
        if v is None or not self.voice_var.get():
            return
        if len(results) == 1:
            speech = (results[0].get("answer") or results[0].get("error") or "").strip()
        else:
            last = results[-1]
            speech = (last.get("answer") or last.get("error") or "").strip()
        if speech and speech not in ("（空）", "已停止"):
            v.speak(speech)

    def _on_close(self):
        try:
            self._stop_voice()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.stop_event.set()
        except Exception:  # noqa: BLE001
            pass
        self.root.destroy()

    # ---- task submission -----------------------------------------------------
    def start(self):
        task = self.task_text.get("1.0", "end").strip()
        if not task:
            messagebox.showwarning("提示", "请先填写任务")
            return
        self.task_text.delete("1.0", "end")
        self._submit_task(task)

    def _submit_task(self, task):
        task = (task or "").strip()
        if not task:
            return
        root = self.root_var.get().strip() or DEFAULT_ROOT
        gui = bool(self.gui_var.get())
        steps = int(self.steps_var.get() or 30)
        use_memory = bool(self.memory_var.get())

        # 是否已有任务线程在跑（原任务/前一条新指令）→ 走 steering 打断
        pending = [
            t for t in self.threads.values() if not t.get("done")
        ] if self._group_active else []
        if pending:
            ctx_parts = []
            for t in pending:
                ag = t.get("agent")
                if ag is not None:
                    try:
                        ctx_parts.append(ag.progress_summary())
                    except Exception:
                        pass
                    try:
                        ag.request_steer(task)
                    except Exception:
                        pass
            self._log("")
            self._log("=== Steering 打断 ===")
            self._log("新指令：" + task)
            for t in pending:
                self._log(f"[steer] 已通知线程「{t['label']}」让出执行")
            self._spawn_thread(
                task, root, gui, steps, use_memory,
                label=f"新指令#{self._next_tid}",
                steer_context="\n\n".join(ctx_parts),
            )
            self._log("[steer] 新指令已在独立线程启动")
            return

        # 全新的任务组
        self.threads = {}
        self._merge_results = []
        self._group_active = True
        self.stop_event.clear()
        self.ctx_var.set("上下文: -")
        self._set_running(True)
        # 日志只追加、不清空：任务开始后继续滚动显示
        self._log("")
        self._log("=== 新任务 ===")
        self._log("输入：" + task)
        if use_memory:
            self._log("[memory] 已启用历史记忆")
        self._spawn_thread(
            task, root, gui, steps, use_memory,
            label="原任务", steer_context="",
        )

    def _spawn_thread(self, task, root, gui, steps, use_memory, label, steer_context):
        tid = self._next_tid
        self._next_tid += 1
        rec = {"id": tid, "task": task, "label": label, "thread": None,
               "agent": None, "done": False}
        self.threads[tid] = rec
        self._set_running(True)
        th = threading.Thread(
            target=self._run_agent,
            args=(tid, task, root, gui, steps, use_memory, steer_context, label),
            daemon=True,
        )
        rec["thread"] = th
        th.start()

    def _on_task_enter(self, _event=None):
        self.start()
        return "break"

    def _on_task_newline(self, _event=None):
        self.task_text.insert("insert", "\n")
        return "break"

    def stop(self):
        self.stop_event.set()
        self._log("[ui] 已请求停止，等待各线程结束…")

    def _run_agent(self, tid, task, root, gui, steps, use_memory, steer_context, label):
        try:
            cfg = load_config(CONFIG_PATH)
            sandbox = Sandbox(root)
            memory = SessionMemory(MEMORY_PATH, enabled=use_memory)
            agent = WindowsAgent(
                cfg,
                sandbox,
                allow_gui=gui,
                max_steps=steps,
                on_log=lambda m: self.queue.put(("log", m)),
                on_screenshot=lambda p: self.queue.put(("shot", p)),
                on_context=lambda est, lim: self.queue.put(("ctx", (est, lim))),
                stop_event=self.stop_event,
                memory=memory,
                steer_context=steer_context,
            )
            rec = self.threads.get(tid)
            if rec is not None:
                rec["agent"] = agent
            answer = agent.run(task)
            self.queue.put(("thread_done", {
                "id": tid, "task": task, "label": label,
                "answer": answer, "error": "",
            }))
        except Exception as e:  # noqa: BLE001
            self.queue.put(("thread_done", {
                "id": tid, "task": task, "label": label,
                "answer": "", "error": f"{type(e).__name__}: {e}",
            }))

    # ---- queue ---------------------------------------------------
    def _drain(self):
        try:
            for _ in range(50):
                kind, payload = self.queue.get_nowait()
                if kind == "log":
                    self._log(payload)
                elif kind == "shot":
                    self._show_shot(payload)
                elif kind == "ctx":
                    est, limit = payload
                    pct = est * 100 // max(limit, 1)
                    self.ctx_var.set(
                        f"上下文 ≈ {est / 1000:.1f}k / {limit / 1000:.0f}k ({pct}%)"
                    )
                elif kind == "thread_done":
                    self._on_thread_done(payload)
                elif kind == "models":
                    self._apply_models(payload)
                elif kind == "voice_text":
                    self._on_voice_text(payload)
                elif kind == "voice_state":
                    self._on_voice_state(*payload)
        except queue.Empty:
            pass
        self.root.after(120, self._drain)

    def _on_thread_done(self, info):
        tid = info.get("id")
        rec = self.threads.get(tid)
        if rec is not None:
            rec["done"] = True
        if info.get("error"):
            self._log(f"[线程 {info['label']}] 出错：{info['error']}")
        else:
            self._log(f"[线程 {info['label']}] 结束：{info.get('answer') or '（空）'}")
        self._merge_results.append(info)
        # 还有线程没结束就继续等（原任务线程与 steer 线程各自跑完）
        if any(not t.get("done") for t in self.threads.values()):
            return
        results = sorted(self._merge_results, key=lambda x: x["id"])
        self._log("")
        if len(results) == 1 and results[0]["label"] == "原任务":
            self._log("=== 最终答案 ===")
            self._log(results[0].get("answer") or "（空）")
        else:
            self._log("=== 归并结果 ===")
            for r in results:
                self._log(f"【{r['label']}】{r['task']}")
                if r.get("error"):
                    self._log("  错误：" + r["error"])
                else:
                    self._log("  结果：" + (r.get("answer") or "（空）"))
            summary = "；".join(
                f"{r['label']}→{(r.get('answer') or r.get('error') or '空')[:120]}"
                for r in results
            )
            self._log("归并：" + summary)
        ok = all(not r.get("error") for r in results)
        self._group_active = False
        self._set_running(False)
        self.status_var.set("完成" if ok else "失败")
        self.refresh_memory()
        self._speak_results(results)

    def _log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")
        if isinstance(text, str) and text.startswith("[voice]"):
            self._term_write(text)

    def _clear_log(self):
        self.log.configure(state="normal")
        self.log.delete("1.0", "end")
        self.log.configure(state="disabled")

    def _show_shot(self, path):
        self.last_shot_path = path
        self._render_preview()

    def _on_preview_resize(self, _event=None):
        if not self.last_shot_path:
            return
        if self._resize_job is not None:
            try:
                self.root.after_cancel(self._resize_job)
            except Exception:
                pass
        self._resize_job = self.root.after(120, self._render_preview)

    def _render_preview(self):
        self._resize_job = None
        if not self.last_shot_path:
            return
        try:
            w = self.preview.winfo_width()
            h = self.preview.winfo_height()
            if w < 60 or h < 60:
                w, h = 520, 320
            img = Image.open(self.last_shot_path)
            img.thumbnail((max(w - 8, 40), max(h - 8, 40)))
            self.photo = ImageTk.PhotoImage(img)
            self.preview.configure(image=self.photo, text="")
        except Exception as e:  # noqa: BLE001
            self._log(f"[ui] 截图显示失败: {e}")

    def _set_running(self, running):
        self.status_var.set("运行中" if running else "待命")
        # 运行中仍允许提交：作为 steering 新指令打断当前任务
        self.run_btn.configure(
            state="normal",
            text="发送新指令(Steer)" if running else "开始执行",
        )
        self.stop_btn.configure(state="normal" if running else "disabled")


def main():
    enable_dpi_awareness()
    root = tk.Tk()
    try:
        style = ttk.Style()
        if "vista" in style.theme_names():
            style.theme_use("vista")
    except Exception:
        pass
    app = App(root)
    root.protocol("WM_DELETE_WINDOW", app._on_close)
    root.mainloop()


if __name__ == "__main__":
    main()
