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
    args = parser.parse_args(argv)

    if args.clear_memory:
        SessionMemory(args.session, enabled=True).clear()
        print(f"[memory] 已清空: {args.session}")
        return 0
    if not args.task:
        parser.error("--task 必填（除非使用 --clear-memory）")

    cfg = load_config(args.config or os.path.join(here, "config.json"))
    if args.model:
        cfg["api_model"] = args.model
    if args.mode:
        cfg["execution_mode"] = args.mode
    sandbox = Sandbox(args.root)
    memory = SessionMemory(args.session, enabled=not args.no_memory)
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


if __name__ == "__main__":
    sys.exit(main())
