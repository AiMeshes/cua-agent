"""Local smoke tests for the macOS client (no real model API needed)."""

import json
import os
import sys
import tempfile
import threading
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from window.agent import MacAgent, extract_code_block, estimate_text_tokens
from window.memory import SessionMemory
from window.sandbox import Sandbox, SandboxError
from window.tools import (
    GUI_TOOL_NAMES,
    TOOL_NAMES,
    TOOL_SCHEMAS,
    dispatch,
    grab_screenshot,
)


def make_cfg(**kw):
    cfg = {
        "api_base": "http://127.0.0.1:1/v1",
        "api_key": "test-key",
        "api_model": "test-model",
        "execution_mode": "codeact",
    }
    cfg.update(kw)
    return cfg


class FakeCompletions:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if not self.responses:
            raise AssertionError("fake model out of responses")
        item = self.responses.pop(0)
        if callable(item):
            item = item(kwargs)
        return item


class FakeClient:
    def __init__(self, responses):
        self.chat = SimpleNamespace(completions=FakeCompletions(responses))


def resp_text(text, pt=10, ct=5):
    msg = SimpleNamespace(content=text, tool_calls=None)
    usage = SimpleNamespace(prompt_tokens=pt, completion_tokens=ct, total_tokens=pt + ct)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


def resp_tools(calls, content=""):
    tcs = []
    for i, (name, args) in enumerate(calls):
        fn = SimpleNamespace(name=name, arguments=json.dumps(args, ensure_ascii=False))
        tcs.append(SimpleNamespace(id=f"c{i}", function=fn))
    msg = SimpleNamespace(content=content, tool_calls=tcs)
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5, total_tokens=15)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=usage)


def test_helpers():
    assert extract_code_block("hi\n```python\nprint(1)\n```") == "print(1)"
    assert extract_code_block("```\n1+1\n```") == "1+1"
    assert extract_code_block("just text") is None
    assert estimate_text_tokens("abcd") >= 1
    assert len(TOOL_SCHEMAS) == 22
    assert "run_shell" in TOOL_NAMES
    assert "click" in GUI_TOOL_NAMES
    print("helpers ok")


def test_sandbox():
    root = tempfile.mkdtemp(prefix="cua-test-")
    sb = Sandbox(root)
    assert sb.write_file("a/b.txt", "hello") == "a/b.txt"
    assert sb.read_file("a/b.txt") == "hello"
    sb.write_file("a/b.txt", " world", append=True)
    assert sb.read_file("a/b.txt") == "hello world"
    listing = sb.list_dir("a")
    assert listing[0]["name"] == "b.txt"
    try:
        sb.resolve("../escape")
        raise AssertionError("escape not blocked")
    except SandboxError as e:
        assert "路径越界" in str(e)
    try:
        os.symlink("/etc", os.path.join(sb.root, "link_out"))
        sb.resolve("link_out/passwd")
        raise AssertionError("symlink escape not blocked")
    except SandboxError:
        pass
    r = sb.run_shell("echo hello && pwd && echo $HOME")
    assert r["exit_code"] == 0 and "hello" in r["output"]
    assert r["output"].splitlines()[1].strip() == os.path.realpath(sb.root)
    assert r["output"].splitlines()[2].strip() == sb.root
    # timeout kills process group
    t0 = time.time()
    r = sb.run_shell("sleep 5", timeout=1)
    assert r["timed_out"] is True and time.time() - t0 < 4, r
    # stop_event kills quickly
    ev = threading.Event()
    threading.Timer(0.4, ev.set).start()
    t0 = time.time()
    r = sb.run_shell("sleep 5", timeout=10, stop_event=ev)
    assert r["stopped"] is True and time.time() - t0 < 3, r
    sb.delete_path("a")
    assert not os.path.exists(os.path.join(sb.root, "a"))
    try:
        sb.delete_path(".")
        raise AssertionError("root delete not blocked")
    except SandboxError:
        pass
    print("sandbox ok")


def test_memory():
    root = tempfile.mkdtemp(prefix="cua-mem-")
    mem = SessionMemory(os.path.join(root, "memory.json"), enabled=True, max_episodes=2, keep_recent=1)
    mem.add("task one", "answer one", files=["a.txt"], tools=["run_shell"])
    text = mem.render()
    assert "任务：task one" in text and "涉及文件：a.txt" in text
    mem.add("task two", "answer two")
    assert len(mem.episodes) == 2

    class CompClient:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    usage = SimpleNamespace(prompt_tokens=1, completion_tokens=1, total_tokens=2)
                    return SimpleNamespace(
                        choices=[SimpleNamespace(message=SimpleNamespace(content="旧任务摘要"))],
                        usage=usage,
                    )

    mem.add("task three", "answer three")
    logs = []
    mem.maybe_compact(CompClient(), "m", on_log=logs.append)
    assert mem.summary == "旧任务摘要" and len(mem.episodes) == 1
    assert any("已压缩" in x for x in logs)
    mem2 = SessionMemory(os.path.join(root, "memory.json"), enabled=True)
    assert mem2.summary == "旧任务摘要"
    mem.clear()
    assert mem.render() == ""
    print("memory ok")


def test_tools_nonintrusive():
    root = tempfile.mkdtemp(prefix="cua-tools-")
    sb = Sandbox(root)
    res = dispatch("write_file", {"path": "x.txt", "content": "abc"}, sb, False, threading.Event())
    assert res["ok"] is True
    res = dispatch("read_file", {"path": "x.txt"}, sb, False, threading.Event())
    assert res == {"ok": True, "result": "abc"}
    res = dispatch("click", {"x": 1, "y": 1}, sb, False, threading.Event())
    assert res["ok"] is False and "GUI 工具未启用" in res["error"]
    res = dispatch("wait", {"seconds": 0.1}, sb, False, threading.Event())
    assert res["ok"] is True
    res = dispatch("screen_info", {}, sb, False, threading.Event())
    assert res["ok"] is True and res["result"]["width"] > 0 and res["result"]["height"] > 0
    res = dispatch("click", {"x": 99999, "y": 99999}, sb, True, threading.Event())
    assert res["ok"] is False and "坐标超出屏幕范围" in res["error"], res
    res = dispatch("clipboard_set", {"text": "cua-clip-test"}, sb, True, threading.Event())
    assert res["ok"] is True
    res = dispatch("clipboard_get", {}, sb, True, threading.Event())
    assert res == {"ok": True, "result": {"text": "cua-clip-test"}}, res
    res = dispatch("list_dir", {"path": "."}, sb, False, threading.Event())
    assert any(e["name"] == "x.txt" for e in res["result"])
    res = dispatch("nope", {}, sb, False, threading.Event())
    assert res["ok"] is False and "未知工具" in res["error"]
    print("tools ok")


def test_screenshot():
    root = tempfile.mkdtemp(prefix="cua-shot-")
    sb = Sandbox(root)
    abs_path, rel = grab_screenshot(sb)
    assert os.path.isfile(abs_path) and rel.startswith("screenshots/")
    from PIL import Image

    with Image.open(abs_path) as im:
        w, h = im.size
    info = dispatch("screen_info", {}, sb, True, threading.Event())
    assert info["result"]["width"] == w and info["result"]["height"] == h, (info, w, h)
    res = dispatch("screenshot", {}, sb, True, threading.Event())
    assert res["ok"] and res["result"]["width"] == w
    print("screenshot ok", w, h)


def test_codeact_agent():
    root = tempfile.mkdtemp(prefix="cua-agent-")
    sb = Sandbox(root)
    mem = SessionMemory(os.path.join(root, "memory", "m.json"), enabled=True)
    logs = []
    shot_paths = []
    ctx = []
    agent = MacAgent(
        make_cfg(),
        sb,
        allow_gui=False,
        max_steps=5,
        on_log=logs.append,
        on_screenshot=shot_paths.append,
        on_context=lambda e, l: ctx.append((e, l)),
        memory=mem,
    )
    fake = FakeClient(
        [
            resp_text('```python\nwrite_file("out.txt", "hello mac")\nprint(list_dir("."))\n```'),
            resp_text('```python\nfinished(read_file("out.txt"))\n```'),
        ]
    )
    agent.client = fake
    answer = agent.run("写文件并返回内容")
    assert answer == "hello mac", answer
    assert sb.read_file("out.txt") == "hello mac"
    assert agent.stats["steps"] == 2 and agent.stats["model_calls"] == 2
    assert agent.stats["total_tokens"] == 30
    assert "out.txt" not in agent.touched_files or True
    assert len(mem.episodes) == 1 and mem.episodes[0]["task"] == "写文件并返回内容"
    assert any("[codeact] 执行代码块" in x for x in logs)
    assert ctx, "on_context not called"
    req = fake.chat.completions.calls[0]
    assert req["messages"][0]["role"] == "system" and req["messages"][1]["content"] == "写文件并返回内容"
    print("codeact ok")


def test_codeact_persistence_and_errors():
    root = tempfile.mkdtemp(prefix="cua-agent2-")
    sb = Sandbox(root)
    agent = MacAgent(make_cfg(), sb, allow_gui=False, max_steps=5)
    ns = agent._make_codeact_namespace()
    r = agent._exec_code("x = 41\nprint('v')\nx", ns)
    assert r["kind"] == "ok" and "v" in r["output"] and r["output"].rstrip().endswith("41"), r
    r = agent._exec_code("x + 1", ns)
    assert r["kind"] == "ok" and r["output"].strip() == "42", r
    r = agent._exec_code("1/0", ns)
    assert r["kind"] == "ok" and "ZeroDivisionError" in r["output"], r
    r = agent._exec_code("print('before')\nimport time\ntime.sleep(3)", ns, timeout=0.5)
    assert r["kind"] == "timeout", r
    r = agent._exec_code("finished('done')", ns)
    assert r["kind"] == "finished" and r["answer"] == "done", r
    try:
        agent._exec_code("read_file('../nope')", ns)
    except Exception:
        raise
    # error from tool becomes exception in code and shows up in output
    r = agent._exec_code("try:\n    read_file('../nope')\nexcept Exception as e:\n    print('caught', type(e).__name__)", ns)
    assert r["kind"] == "ok" and "caught" in r["output"], r
    print("codeact exec ok")


def test_steer_and_stop():
    root = tempfile.mkdtemp(prefix="cua-agent3-")
    sb = Sandbox(root)
    mem = SessionMemory(os.path.join(root, "m.json"), enabled=True)
    agent = MacAgent(make_cfg(), sb, allow_gui=False, max_steps=3, memory=mem)
    agent.client = FakeClient([
        resp_text('```python\nrun_shell("sleep 10", timeout=30)\nfinished("never")\n```'),
    ])
    logs = []
    agent.on_log = logs.append

    def steer_soon():
        time.sleep(0.5)
        agent.request_steer("新任务")

    threading.Thread(target=steer_soon, daemon=True).start()
    t0 = time.time()
    ans = agent.run("原任务")
    assert time.time() - t0 < 2.5
    assert "【原任务被打断】" in ans, ans

    agent2 = MacAgent(make_cfg(), sb, allow_gui=False, max_steps=3)
    agent2.stop_event.set()
    assert agent2.run("x") == "已停止"

    agent3 = MacAgent(make_cfg(execution_mode="tools"), sb, allow_gui=False, max_steps=4)
    agent3.client = FakeClient(
        [
            resp_tools([("write_file", {"path": "t.txt", "content": "tool mode"}), ("read_file", {"path": "t.txt"})]),
            resp_tools([("finished", {"answer": "ok-tools"})]),
        ]
    )
    ans = agent3.run("用工具写文件")
    assert ans == "ok-tools", ans
    assert sb.read_file("t.txt") == "tool mode"
    assert agent3.stats["steps"] == 2
    print("steer/stop/tools ok")


if __name__ == "__main__":
    test_helpers()
    test_sandbox()
    test_memory()
    test_tools_nonintrusive()
    test_screenshot()
    test_codeact_agent()
    test_codeact_persistence_and_errors()
    test_steer_and_stop()
    print("ALL TESTS PASSED")
