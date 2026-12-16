"""Tkinter desktop client for the Windows CUA agent."""
import ctypes
import os
import queue
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk

from PIL import Image, ImageTk

from .agent import WindowsAgent, load_config
from .memory import SessionMemory
from .sandbox import Sandbox

DEFAULT_ROOT = os.path.join(os.path.expanduser("~"), "CUA-Sandbox")
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
MEMORY_PATH = os.path.join(HERE, "memory", "session.json")


def enable_dpi_awareness():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title("agent 客户端")
        self.root.geometry("1080x760")
        self.root.minsize(900, 640)
        self.queue = queue.Queue()
        self.stop_event = threading.Event()
        self.worker = None
        self.sandbox_root = DEFAULT_ROOT
        self.photo = None
        self._build()
        self._load_model_label()
        self.refresh_memory()
        self.root.after(120, self._drain)

    # ---- ui ------------------------------------------------------
    def _build(self):
        top = ttk.Frame(self.root, padding=12)
        top.pack(fill="x")

        ttk.Label(top, text="任务（Enter 执行）").grid(row=0, column=0, sticky="nw", pady=4)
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
        self.model_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.model_var, foreground="#666").pack(
            side="right"
        )
        self.ctx_var = tk.StringVar(value="上下文: -")
        ttk.Label(bar, textvariable=self.ctx_var, foreground="#666").pack(
            side="right", padx=8
        )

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
        try:
            cfg = load_config(CONFIG_PATH)
            self.model_var.set(f"模型：{cfg.get('api_model')}")
        except Exception as e:  # noqa: BLE001
            self.model_var.set(f"配置错误：{e}")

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

    def start(self):
        if self.worker and self.worker.is_alive():
            return
        task = self.task_text.get("1.0", "end").strip()
        if not task:
            messagebox.showwarning("提示", "请先填写任务")
            return
        root = self.root_var.get().strip() or DEFAULT_ROOT
        gui = bool(self.gui_var.get())
        steps = int(self.steps_var.get() or 30)
        use_memory = bool(self.memory_var.get())
        self.task_text.delete("1.0", "end")
        self.stop_event.clear()
        self.ctx_var.set("上下文: -")
        self._set_running(True)
        # 日志只追加、不清空：任务开始后继续滚动显示
        self._log("")
        self._log("=== 新任务 ===")
        self._log("输入：" + task)
        if use_memory:
            self._log("[memory] 已启用历史记忆")
        self.worker = threading.Thread(
            target=self._run_agent,
            args=(task, root, gui, steps, use_memory),
            daemon=True,
        )
        self.worker.start()

    def _on_task_enter(self, _event=None):
        self.start()
        return "break"

    def _on_task_newline(self, _event=None):
        self.task_text.insert("insert", "\n")
        return "break"

    def stop(self):
        self.stop_event.set()
        self._log("[ui] 已请求停止，等待当前步骤结束…")

    def _run_agent(self, task, root, gui, steps, use_memory):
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
            )
            answer = agent.run(task)
            self.queue.put(("done", answer))
        except Exception as e:  # noqa: BLE001
            self.queue.put(("error", f"{type(e).__name__}: {e}"))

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
                elif kind == "done":
                    self._log("\n=== 最终答案 ===")
                    self._log(payload or "（空）")
                    self.status_var.set("完成")
                    self._set_running(False)
                    self.refresh_memory()
                elif kind == "error":
                    self._log(f"[错误] {payload}")
                    self.status_var.set("失败")
                    self._set_running(False)
                    self.refresh_memory()
        except queue.Empty:
            pass
        self.root.after(120, self._drain)

    def _log(self, text):
        self.log.configure(state="normal")
        self.log.insert("end", text + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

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
        self.run_btn.configure(state="disabled" if running else "normal")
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
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
