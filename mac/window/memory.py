"""Durable multi-turn session memory for the macOS client.

Each finished task is recorded as an episode (task, answer, files, tools).
Recent episodes are injected into the system prompt; when the list grows past
max_episodes, older ones are compressed into a rolling summary by the model.
The file is plain JSON so it can be inspected/removed by the user.
"""

import json
import os
import time


class SessionMemory:
    def __init__(self, path=None, enabled=True, max_episodes=12, keep_recent=8):
        self.path = os.path.abspath(os.path.expanduser(path)) if path else None
        self.enabled = bool(enabled)
        self.max_episodes = max(1, int(max_episodes))
        self.keep_recent = max(0, int(keep_recent))
        self.summary = ""
        self.episodes = []
        self._load()

    def _load(self):
        if not self.path:
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                self.summary = str(data.get("summary") or "")
                episodes = data.get("episodes") or []
                if isinstance(episodes, list):
                    self.episodes = [e for e in episodes if isinstance(e, dict)]
        except (OSError, ValueError):
            self.summary = ""
            self.episodes = []

    def save(self):
        if not self.enabled or not self.path:
            return
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = self.path + ".tmp"
        payload = {
            "version": 1,
            "summary": self.summary,
            "episodes": self.episodes,
        }
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def add(self, task, answer, files=None, tools=None):
        if not self.enabled:
            return
        self.episodes.append(
            {
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "task": str(task).strip()[:2000],
                "answer": str(answer).strip()[:4000],
                "files": sorted({str(x) for x in (files or [])})[:20],
                "tools": sorted({str(x) for x in (tools or [])})[:30],
            }
        )
        self.save()

    def clear(self):
        self.summary = ""
        self.episodes = []
        self.save()

    def render(self, max_items=12, item_chars=300, summary_chars=2000):
        if not self.enabled:
            return ""
        lines = []
        if self.summary:
            lines.append("较早任务的摘要：" + self.summary[:summary_chars])
        if self.episodes:
            lines.append("最近任务：")
            for ep in self.episodes[-max_items:]:
                task = " ".join(str(ep.get("task") or "").split())
                answer = " ".join(str(ep.get("answer") or "").split())
                if len(task) > item_chars:
                    task = task[: item_chars - 1] + "…"
                if len(answer) > item_chars:
                    answer = answer[: item_chars - 1] + "…"
                line = f"- [{ep.get('time', '')}] 任务：{task} → 答案：{answer}"
                files = ep.get("files") or []
                if files:
                    line += "；涉及文件：" + ", ".join(str(x) for x in files[:5])
                lines.append(line)
        return "\n".join(lines)

    def maybe_compact(self, client, model, on_log=None):
        log = on_log or (lambda *a: None)
        if not self.enabled or len(self.episodes) <= self.max_episodes:
            return
        keep = min(self.keep_recent, len(self.episodes))
        old_episodes = self.episodes[:-keep] if keep else list(self.episodes)
        recent = self.episodes[-keep:] if keep else []
        payload = json.dumps(
            {"previous_summary": self.summary, "old_episodes": old_episodes},
            ensure_ascii=False,
        )[:12000]
        try:
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {
                        "role": "system",
                        "content": "你是会话记忆压缩器。把旧的任务记录压缩成简洁的中文摘要，保留：用户目标、达成的结果、重要文件路径或事实、未完成事项。不要编造，不超过 600 字。",
                    },
                    {
                        "role": "user",
                        "content": "已有较早摘要（可能为空）：\n"
                        + (self.summary or "（空）")
                        + "\n\n待压缩的旧任务记录：\n"
                        + payload
                        + "\n\n请输出合并后的新摘要正文。",
                    },
                ],
                temperature=0.2,
                max_tokens=800,
            )
            summary = (resp.choices[0].message.content or "").strip()[:2000]
            if not summary:
                raise RuntimeError("模型返回空摘要")
            self.summary = summary
            self.episodes = recent
            self.save()
            log(f"[memory] 已压缩 {len(old_episodes)} 条较早记录为摘要")
        except Exception as e:
            log("[memory] 压缩失败，保留原始记录：" + str(e))
