"""Entry point for the macOS CUA desktop client."""

import sys


def _check():
    from window.agent import load_config

    cfg = load_config()
    print("CUA macOS client: OK")
    print("api_base:", cfg.get("api_base"))
    print("api_model:", cfg.get("api_model"))
    print("api_key_set:", bool(cfg.get("api_key")))
    print("execution_mode:", cfg.get("execution_mode") or "codeact")


def _selftest():
    import os
    import tempfile

    from window.memory import SessionMemory
    from window.sandbox import Sandbox

    root = tempfile.mkdtemp(prefix="cua-selftest-")
    sb = Sandbox(root)
    sb.write_file("hello.txt", "你好 mac")
    assert sb.read_file("hello.txt") == "你好 mac"
    res = sb.run_shell("echo ok && pwd")
    assert res["exit_code"] == 0 and "ok" in res["output"]
    try:
        sb.resolve("../outside")
        raise AssertionError("路径越界未被拦截")
    except Exception as e:
        assert "路径越界" in str(e)
    mem = SessionMemory(os.path.join(root, "memory.json"), enabled=True)
    mem.add("t", "a")
    assert "任务：t" in mem.render()
    mem.clear()
    assert mem.render() == ""
    print("CUA macOS selftest: OK")


def main():
    args = sys.argv[1:]
    if "--check" in args:
        _check()
        return
    if "--selftest" in args:
        _selftest()
        return
    from window.app import main as run_app

    run_app()


if __name__ == "__main__":
    main()
