"""Headless entry point: python -m window.cli --task "..." [--gui]."""
import argparse
import os
import sys

from .agent import WindowsAgent, load_config
from .memory import SessionMemory
from .sandbox import Sandbox


def enable_dpi_awareness():
    try:
        import ctypes

        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass


def main(argv=None):
    enable_dpi_awareness()
    if getattr(sys, "frozen", False):
        here = os.path.dirname(os.path.abspath(sys.executable))
    else:
        here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="CUA Windows client (headless)")
    parser.add_argument("--task", help="要执行的任务")
    parser.add_argument(
        "--root",
        default=os.path.join(os.path.expanduser("~"), "CUA-Sandbox"),
        help="沙箱根目录",
    )
    parser.add_argument("--config", default=None, help="配置文件路径")
    parser.add_argument(
        "--gui", dest="gui", action="store_true", help="启用 GUI 工具（默认）"
    )
    parser.add_argument(
        "--no-gui", dest="gui", action="store_false", help="禁用 GUI 工具"
    )
    parser.set_defaults(gui=True)
    parser.add_argument("--max-steps", type=int, default=30)
    parser.add_argument(
        "--model", default=None, help="覆盖 config.json 中的 api_model（切换模型）"
    )
    parser.add_argument(
        "--mode", choices=["codeact", "tools"], default=None,
        help="执行模式：codeact（默认，Python 代码块）或 tools（function calling）",
    )
    parser.add_argument(
        "--session",
        default=os.path.join(here, "memory", "session.json"),
        help="历史记忆文件路径",
    )
    parser.add_argument("--no-memory", action="store_true", help="禁用历史记忆")
    parser.add_argument(
        "--clear-memory", action="store_true", help="清空历史记忆后退出"
    )
    parser.add_argument(
        "--voice", action="store_true",
        help="语音交互模式：终端里持续语音输入 → 执行任务 → 语音播报（Ctrl+C 退出）",
    )
    parser.add_argument(
        "--voice-no-barge-in", dest="voice_barge_in", action="store_false",
        help="语音模式下关闭语音打断（半双工：播报时不听麦）",
    )
    parser.set_defaults(voice_barge_in=True)
    args = parser.parse_args(argv)

    if args.clear_memory:
        SessionMemory(args.session, enabled=True).clear()
        print(f"[memory] 已清空: {args.session}")
        return 0
    if not args.task and not args.voice:
        parser.error("--task 必填（除非使用 --clear-memory 或 --voice）")

    cfg = load_config(args.config or os.path.join(here, "config.json"))
    if args.model:
        cfg["api_model"] = args.model
    if args.mode:
        cfg["execution_mode"] = args.mode
    sandbox = Sandbox(args.root)
    memory = SessionMemory(args.session, enabled=not args.no_memory)
    if args.voice:
        return _run_voice_loop(args, cfg, sandbox, memory, here)
    agent = WindowsAgent(
        cfg,
        sandbox,
        allow_gui=bool(args.gui),
        max_steps=args.max_steps,
        on_log=lambda m: print(m, flush=True),
        on_screenshot=lambda p: print(f"[shot] {p}", flush=True),
        on_context=lambda est, lim: print(
            f"[context] ≈ {est} / {lim} tokens ({est * 100 // max(lim, 1)}%)",
            flush=True,
        ),
        memory=memory,
    )
    answer = agent.run(args.task)
    print("\n=== ANSWER ===")
    print(answer)
    s = agent.stats
    print(
        f"[stats] mode={agent.execution_mode} steps={s['steps']} "
        f"model_calls={s['model_calls']} prompt_tokens={s['prompt_tokens']} "
        f"completion_tokens={s['completion_tokens']} total_tokens={s['total_tokens']}"
    )
    if memory.enabled:
        print(
            f"[memory] 共 {len(memory.episodes)} 条历史记录（{args.session}）"
        )
    return 0


def _run_voice_loop(args, cfg, sandbox, memory, here):
    """Terminal voice loop: listen -> run task -> speak answer; say something
    while the agent is running to steer (interrupt) it."""
    import queue
    import threading

    from .voice import VoiceIO, find_models_dir

    models_dir = find_models_dir(here, cfg)

    def on_log(m):
        print("[voice] " + str(m), flush=True)

    def on_state(state, detail=""):
        print(f"[voice-state] {state} {detail}".strip(), flush=True)

    voice = VoiceIO(
        models_dir,
        on_utterance=lambda t: utt_q.put(t),
        on_state=on_state,
        on_log=on_log,
        tts_voice=str(cfg.get("voice_tts_voice") or "zh-CN-XiaoxiaoNeural"),
        tts_prefer=str(cfg.get("voice_tts_prefer") or "edge"),
        barge_in=bool(args.voice_barge_in),
        echo_factor=float(cfg.get("voice_echo_factor", 0.5)),
        echo_floor=float(cfg.get("voice_echo_floor", 0.02)),
        input_device=cfg.get("voice_input_device"),
        output_device=cfg.get("voice_output_device"),
        asr_language=str(cfg.get("voice_asr_language") or "zh"),
    )
    utt_q: "queue.Queue[str]" = queue.Queue()
    task_q: "queue.Queue[tuple[str, str]]" = queue.Queue()
    state = {"agent": None, "busy": False}

    def make_agent(ctx=""):
        return WindowsAgent(
            cfg,
            sandbox,
            allow_gui=bool(args.gui),
            max_steps=args.max_steps,
            on_log=lambda m: print(m, flush=True),
            on_screenshot=lambda p: print(f"[shot] {p}", flush=True),
            on_context=lambda est, lim: print(
                f"[context] ≈ {est} / {lim} tokens ({est * 100 // max(lim, 1)}%)",
                flush=True,
            ),
            memory=memory,
            steer_context=ctx,
        )

    def listener():
        while True:
            text = utt_q.get()
            if text is None:
                return
            text = (text or "").strip()
            if not text:
                continue
            voice.stop_speaking()
            ctx = ""
            if state["busy"] and state["agent"] is not None:
                try:
                    ctx = state["agent"].progress_summary()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    state["agent"].request_steer(text)
                except Exception:  # noqa: BLE001
                    pass
                print("[steer] 收到新指令，打断当前任务", flush=True)
            task_q.put((text, ctx))

    print(f"[voice] 模型目录：{models_dir}", flush=True)
    print("[voice] 语音交互已启动：直接说话即可；工作中/播报中说话=打断（Ctrl+C 退出）", flush=True)
    voice.start()
    threading.Thread(target=listener, daemon=True).start()
    if args.task:
        task_q.put((args.task, ""))
    try:
        while True:
            text, ctx = task_q.get()
            agent = make_agent(ctx)
            state["agent"] = agent
            state["busy"] = True
            print("", flush=True)
            print("=== 新指令（已打断原任务） ===" if ctx else "=== 任务 ===", flush=True)
            print("输入：" + text, flush=True)
            try:
                answer = agent.run(text)
            except Exception as e:  # noqa: BLE001
                answer = f"出错：{type(e).__name__}: {e}"
            state["busy"] = False
            state["agent"] = None
            s = agent.stats
            print("\n=== ANSWER ===", flush=True)
            print(answer, flush=True)
            print(
                f"[stats] steps={s['steps']} model_calls={s['model_calls']} "
                f"total_tokens={s['total_tokens']}",
                flush=True,
            )
            if (
                answer
                and not str(answer).startswith("【原任务被打断】")
                and task_q.empty()
            ):
                voice.speak(answer)
    except KeyboardInterrupt:
        print("\n[voice] 退出语音模式", flush=True)
        return 0
    finally:
        try:
            voice.stop()
            utt_q.put(None)
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    sys.exit(main())
