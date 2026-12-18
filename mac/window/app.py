"""Tkinter desktop client for the macOS CUA agent."""

import json
import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import urllib.request
from tkinter import messagebox, scrolledtext, ttk

from PIL import Image, ImageTk

from .agent import (
    BUILTIN_MODELS,
    MEMORY_PATH,
    load_config,
    save_model_choice,
)
from .memory import SessionMemory
from .sandbox import Sandbox
from .agent import MacAgent


DEFAULT_ROOT = os.path.join(os.path.expanduser("~"), "CUA-Sandbox")
UI_FONT = "PingFang SC"
LOG_FONT = "Menlo"

TIP_TEXT = (
    "说明：命令与文件工具只在沙箱目录内执行；GUI 工具默认开启、会操作真实桌面。"
    "首次使用请在“系统设置 → 隐私与安全性”中为 agent 客户端授予“辅助功能”和“屏幕录制”权限。"
    "紧急停止：点“停止”按钮。进程级沙箱不是虚拟机，请勿用于不受信任的代码。"
)


class App:
    def __init__(self, root):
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
        self.sandbox_root = DEFAULT_ROOT
        self.photo = None
        self._model_meta = {}
        self._model_choices = []
        self.last_shot_path = None
        self._resize_job = None
        self._build()
        self._load_model_label()
        self.refresh_memory()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(30, self._drain)

    # ------------------------------------------------------------------- UI
    def _build(self):
        top = ttk.Frame(self.root, padding=(12, 12, 12, 4))
        top.pack(fill="x")

        ttk.Label(top, text="任务（Enter 执行；运行中提交=Steer）", font=(UI_FONT, 11)).pack(anchor="w")
        self.task_text = tk.Text(
            top, height=4, wrap="word", font=(UI_FONT, 11), relief="solid", borderwidth=1
        )
        self.task_text.pack(fill="x", pady=(4, 8))
        self.task_text.bind("<Return>", self._on_task_enter)
        self.task_text.bind("<Shift-Return>", self._on_task_newline)

        row = ttk.Frame(top)
        row.pack(fill="x", pady=(0, 6))
        row.columnconfigure(1, weight=1)
        ttk.Label(row, text="沙箱").grid(row=0, column=0, sticky="w")
        self.root_var = tk.StringVar(value=DEFAULT_ROOT)
        self.root_entry = ttk.Entry(row, textvariable=self.root_var)
        self.root_entry.grid(row=0, column=1, sticky="ew", padx=(6, 6))
        self.open_btn = ttk.Button(row, text="打开", command=self._open_sandbox)
        self.open_btn.grid(row=0, column=2, sticky="w", padx=(0, 10))
        self.gui_var = tk.BooleanVar(value=True)
        self.gui_chk = ttk.Checkbutton(
            row, text="允许 GUI 工具（默认开启，会操作真实桌面）", variable=self.gui_var
        )
        self.gui_chk.grid(row=0, column=3, sticky="w", padx=(0, 10))
        ttk.Label(row, text="最大步数").grid(row=0, column=4, sticky="w")
        self.steps_var = tk.IntVar(value=30)
        self.steps_spin = ttk.Spinbox(
            row, from_=1, to=100, width=5, textvariable=self.steps_var
        )
        self.steps_spin.grid(row=0, column=5, sticky="w", padx=(4, 10))
        self.memory_var = tk.BooleanVar(value=True)
        self.memory_chk = ttk.Checkbutton(
            row, text="使用历史记忆", variable=self.memory_var
        )
        self.memory_chk.grid(row=0, column=6, sticky="w")

        bar = ttk.Frame(self.root, padding=(12, 0, 12, 8))
        bar.pack(fill="x")
        self.run_btn = ttk.Button(bar, text="开始执行", command=self.start)
        self.run_btn.pack(side="left")
        self.stop_btn = ttk.Button(bar, text="停止", command=self.stop, state="disabled")
        self.stop_btn.pack(side="left", padx=(6, 10))
        self.status_var = tk.StringVar(value="待命")
        self.status_label = tk.Label(
            bar, textvariable=self.status_var, fg="#0a6", font=(UI_FONT, 11)
        )
        self.status_label.pack(side="left")

        self.ctx_var = tk.StringVar(value="上下文: -")
        tk.Label(
            bar, textvariable=self.ctx_var, fg="#666", font=(UI_FONT, 10)
        ).pack(side="right")
        self.model_var = tk.StringVar(value="")
        self.model_box = ttk.Combobox(
            bar,
            textvariable=self.model_var,
            state="readonly",
            width=24,
            values=[],
        )
        self.model_box.pack(side="right", padx=(4, 0))
        self.model_box.bind("<<ComboboxSelected>>", self._on_model_change)
        tk.Label(bar, text="模型：", fg="#666", font=(UI_FONT, 10)).pack(
            side="right", padx=(12, 0)
        )

        body = ttk.PanedWindow(self.root, orient="horizontal")
        body.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        self.body = body

        left = ttk.Frame(body)
        body.add(left, weight=1)
        ttk.Label(left, text="运行日志", font=(UI_FONT, 10)).pack(anchor="w")
        self.log = scrolledtext.ScrolledText(
            left,
            height=20,
            font=(LOG_FONT, 10),
            state="disabled",
            wrap="word",
            relief="solid",
            borderwidth=1,
        )
        self.log.pack(fill="both", expand=True, pady=(4, 0))

        right = ttk.Frame(body)
        body.add(right, weight=1)
        self.right_nb = ttk.Notebook(right)
        self.right_nb.pack(fill="both", expand=True)

        shot_tab = ttk.Frame(self.right_nb)
        self.right_nb.add(shot_tab, text="屏幕截图")
        self.preview = tk.Label(
            shot_tab,
            text="启用 GUI 工具后显示屏幕截图",
            anchor="center",
            background="#111",
            foreground="#aaa",
            font=(UI_FONT, 10),
        )
        self.preview.pack(fill="both", expand=True)
        self.preview.bind("<Configure>", self._on_preview_resize)

        mem_tab = ttk.Frame(self.right_nb)
        self.right_nb.add(mem_tab, text="历史记忆")
        mem_bar = ttk.Frame(mem_tab)
        mem_bar.pack(fill="x", padx=6, pady=(6, 4))
        self.mem_count = tk.StringVar(value="共 0 条记录")
        ttk.Label(mem_bar, textvariable=self.mem_count).pack(side="left")
        ttk.Button(mem_bar, text="清空记忆", command=self.clear_memory).pack(side="right")
        ttk.Button(mem_bar, text="刷新", command=self.refresh_memory).pack(
            side="right", padx=(0, 6)
        )
        self.mem_text = scrolledtext.ScrolledText(
            mem_tab,
            height=20,
            wrap="word",
            font=(UI_FONT, 10),
            state="disabled",
        )
        self.mem_text.pack(fill="both", expand=True, padx=6, pady=(0, 6))

        bottom = ttk.Frame(self.root, padding=(12, 0, 12, 10))
        bottom.pack(fill="x")
        self.tip = tk.Label(
            bottom,
            text=TIP_TEXT,
            foreground="#666",
            anchor="w",
            justify="left",
            wraplength=1020,
            font=(UI_FONT, 9),
        )
        self.tip.pack(fill="x")
        bottom.bind("<Configure>", self._on_tip_resize)

    def _on_tip_resize(self, event):
        try:
            self.tip.configure(wraplength=max(300, event.width - 24))
        except Exception:
            pass

    # --------------------------------------------------------------- models
    def _load_model_label(self):
        self._model_meta = {}
        try:
            cfg = load_config()
            cur = cfg.get("api_model") or ""
            self.model_var.set(cur)
            self.model_box.configure(values=[cur])
            threading.Thread(target=self._fetch_models, args=(cfg, cur), daemon=True).start()
        except Exception as e:
            self.model_var.set("")
            self._log(f"[ui] 配置错误：{e}")

    def _fetch_models(self, cfg, cur):
        try:
            req = urllib.request.Request(
                f"{cfg['api_base'].rstrip('/')}/models",
                headers={
                    "Authorization": "Bearer " + cfg["api_key"],
                    "User-Agent": "cua-macos/1.0",
                },
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                raw = resp.read()
            data = json.loads(raw.decode("utf-8", errors="replace"))
            items = data.get("data", data) if isinstance(data, dict) else data
            models = []
            meta = {}
            for m in items or []:
                if not isinstance(m, dict):
                    continue
                if m.get("type") not in (None, "chat"):
                    continue
                caps = (m.get("capabilities") or {}).get("tools") or {}
                if caps.get("supported") is False:
                    continue
                mid = m.get("id")
                if not mid or mid in models:
                    continue
                mods = (m.get("modalities") or {}).get("input") or []
                vision = any(str(x).startswith("image") for x in mods)
                meta[mid] = {"vision": bool(vision)}
                models.append(mid)
            if not models:
                models = list(BUILTIN_MODELS)
            if cur and cur not in models:
                models.insert(0, cur)
            self.queue.put(("models", (models, meta)))
        except Exception as e:
            self.queue.put(
                ("log", f"[ui] 获取模型列表失败，使用内置列表：{e}")
            )

    def _apply_models(self, payload):
        models, meta = payload
        self._model_meta = meta or {}
        self._model_choices = list(models)
        self.model_box.configure(values=models)

    def _on_model_change(self, _event=None):
        new_model = self.model_var.get().strip()
        if not new_model:
            return
        try:
            save_model_choice(new_model)
        except Exception as e:
            self._log(f"[ui] 保存模型选择失败：{e}")
            return
        meta = getattr(self, "_model_meta", {}).get(new_model, {})
        tip = "（下个任务生效）"
        if meta.get("vision") is False:
            tip += " 注意：该模型不支持图片输入，建议取消勾选 GUI 工具"
        self._log(f"[ui] 模型已切换为：{new_model} {tip}")

    # -------------------------------------------------------------- sandbox
    def _open_sandbox(self):
        root = self.root_var.get().strip() or DEFAULT_ROOT
        try:
            os.makedirs(root, exist_ok=True)
            subprocess.Popen(["/usr/bin/open", root])
        except Exception as e:
            self._log(f"[ui] 打开沙箱失败：{e}")

    # --------------------------------------------------------------- memory
    def refresh_memory(self):
        try:
            mem = SessionMemory(MEMORY_PATH, enabled=True)
            text = mem.render() or "（暂无历史记录）"
            extra = "，含较早任务摘要" if mem.summary else ""
            self.mem_count.set(f"共 {len(mem.episodes)} 条记录{extra}")
            self.mem_text.configure(state="normal")
            self.mem_text.delete("1.0", "end")
            self.mem_text.insert("1.0", text)
            self.mem_text.configure(state="disabled")
        except Exception as e:
            self._log(f"[memory] 读取历史失败：{e}")

    def clear_memory(self):
        if not messagebox.askyesno("清空记忆", "确定清空所有历史任务记录？"):
            return
        try:
            SessionMemory(MEMORY_PATH, enabled=True).clear()
            self.refresh_memory()
            self._log("[memory] 已清空历史记忆")
        except Exception as e:
            self._log(f"[memory] 清空历史失败：{e}")

    # ---------------------------------------------------------------- input
    def _on_task_enter(self, event):
        # Shift+Enter inserts a newline; plain Enter starts / steers.
        if event.state & 0x0001:
            self._on_task_newline(event)
            return "break"
        self.start()
        return "break"

    def _on_task_newline(self, event=None):
        self.task_text.insert("insert", "\n")
        return "break"

    # ------------------------------------------------------------- lifecycle
    def start(self):
        task = self.task_text.get("1.0", "end").strip()
        if not task:
            messagebox.showwarning("提示", "请先填写任务")
            return
        root = self.root_var.get().strip() or DEFAULT_ROOT
        gui = bool(self.gui_var.get())
        try:
            steps = int(self.steps_var.get() or 30)
        except Exception:
            steps = 30
        steps = max(1, min(100, steps))
        use_memory = bool(self.memory_var.get())
        self.task_text.delete("1.0", "end")

        pending = (
            [t for t in self.threads.values() if not t.get("done")]
            if self._group_active
            else []
        )
        if pending:
            ctx_parts = []
            for t in pending:
                ag = t.get("agent")
                if ag is not None:
                    try:
                        ctx_parts.append(ag.progress_summary())
                    except Exception as e:
                        ctx_parts.append(f"（读取进展失败：{e}）")
                    try:
                        ag.request_steer(task)
                    except Exception:
                        pass
            self._log("")
            self._log("=== Steering 打断 ===")
            self._log("新指令：" + task)
            for t in pending:
                self._log(f"[steer] 已通知线程「{t.get('label')}」让出执行")
            self._spawn_thread(
                task,
                root,
                gui,
                steps,
                use_memory,
                label=f"新指令#{self._next_tid}",
                steer_context="\n\n".join(ctx_parts),
            )
            self._log("[steer] 新指令已在独立线程启动")
            return

        self.threads = {}
        self._merge_results = []
        self._group_active = True
        self.stop_event.clear()
        self.ctx_var.set("上下文: -")
        self._set_running(True)
        self._log("")
        self._log("=== 新任务 ===")
        self._log("输入：" + task)
        if use_memory:
            self._log("[memory] 已启用历史记忆")
        self._spawn_thread(task, root, gui, steps, use_memory, label="原任务", steer_context="")

    def _spawn_thread(
        self, task, root, gui, steps, use_memory, label="原任务", steer_context=""
    ):
        tid = self._next_tid
        self._next_tid += 1
        rec = {
            "id": tid,
            "task": task,
            "label": label,
            "thread": None,
            "agent": None,
            "done": False,
        }
        self.threads[tid] = rec
        self._set_running(True)
        th = threading.Thread(
            target=self._run_agent,
            args=(tid, task, root, gui, steps, use_memory, steer_context, label),
            daemon=True,
        )
        rec["thread"] = th
        th.start()

    def _run_agent(self, tid, task, root, gui, steps, use_memory, steer_context, label):
        try:
            cfg = load_config()
            sandbox = Sandbox(root)
            memory = SessionMemory(MEMORY_PATH, enabled=use_memory)
            agent = MacAgent(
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
            self.queue.put(
                (
                    "thread_done",
                    {
                        "id": tid,
                        "task": task,
                        "label": label,
                        "answer": answer,
                        "error": "",
                    },
                )
            )
        except Exception as e:
            self.queue.put(
                (
                    "thread_done",
                    {
                        "id": tid,
                        "task": task,
                        "label": label,
                        "answer": "",
                        "error": f"{type(e).__name__}: {e}",
                    },
                )
            )

    def stop(self):
        self.stop_event.set()
        self._log("[ui] 已请求停止")

    def _on_close(self):
        self.stop_event.set()
        try:
            self.root.destroy()
        except Exception:
            pass

    # ---------------------------------------------------------------- drain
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
                    pct = int(est * 100 // max(limit, 1))
                    self.ctx_var.set(
                        f"上下文 ≈ {est / 1000:.1f}k / {limit / 1000:.0f}k ({pct}%)"
                    )
                elif kind == "thread_done":
                    self._on_thread_done(payload)
                elif kind == "models":
                    self._apply_models(payload)
        except queue.Empty:
            pass
        except Exception as e:
            try:
                self._log(f"[ui] 界面刷新异常：{e}")
            except Exception:
                pass
        try:
            if self.root.winfo_exists():
                self.root.after(30, self._drain)
        except Exception:
            pass

    def _on_thread_done(self, info):
        tid = info.get("id")
        rec = self.threads.get(tid)
        if rec is not None:
            rec["done"] = True
        if info.get("error"):
            self._log(f"[线程 {info.get('label')}] 出错：{info.get('error')}")
        else:
            self._log(
                f"[线程 {info.get('label')}] 结束：{info.get('answer') or '（空）'}"
            )
        self._merge_results.append(info)
        if any(not t.get("done") for t in self.threads.values()):
            return
        results = sorted(self._merge_results, key=lambda x: x["id"])
        self._log("")
        if len(results) == 1 and results[0].get("label") == "原任务":
            self._log("=== 最终答案 ===")
            self._log(results[0].get("answer") or "（空）")
        else:
            self._log("=== 归并结果 ===")
            for r in results:
                self._log(f"【{r.get('label')}】{r.get('task')}")
                if r.get("error"):
                    self._log("  错误：" + r["error"])
                else:
                    self._log("  结果：" + (r.get("answer") or "（空）"))
            summary = "；".join(
                f"{r.get('label')}→{(r.get('answer') or r.get('error') or '空')[:120]}"
                for r in results
            )
            self._log("归并：" + summary)
        ok = all(not r.get("error") for r in results)
        self._group_active = False
        self._set_running(False)
        self.status_var.set("完成" if ok else "失败")
        self.refresh_memory()

    # ------------------------------------------------------------- rendering
    def _log(self, text):
        try:
            self.log.configure(state="normal")
            self.log.insert("end", str(text) + "\n")
            self.log.see("end")
            self.log.configure(state="disabled")
        except Exception:
            pass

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
        try:
            if self._resize_job is not None:
                self.root.after_cancel(self._resize_job)
            self._resize_job = self.root.after(100, self._render_preview)
        except Exception:
            pass

    def _render_preview(self):
        self._resize_job = None
        if not self.last_shot_path:
            return
        try:
            w, h = self.preview.winfo_width(), self.preview.winfo_height()
            if w < 50 or h < 50:
                w, h = 520, 320
            with Image.open(self.last_shot_path) as img:
                img = img.copy()
            resample = getattr(Image, "Resampling", Image).LANCZOS
            img.thumbnail((max(w - 8, 1), max(h - 8, 1)), resample)
            self.photo = ImageTk.PhotoImage(img)
            self.preview.configure(image=self.photo, text="")
        except Exception as e:
            self._log(f"[ui] 截图显示失败：{e}")

    def _set_running(self, running):
        self.status_var.set("运行中" if running else "待命")
        self.run_btn.configure(
            state="normal",
            text="发送新指令(Steer)" if running else "开始执行",
        )
        self.stop_btn.configure(state="normal" if running else "disabled")


def main():
    root = tk.Tk()
    try:
        style = ttk.Style()
        themes = style.theme_names()
        for preferred in ("aqua", "clam"):
            if preferred in themes:
                style.theme_use(preferred)
                break
    except Exception:
        pass
    app = App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
