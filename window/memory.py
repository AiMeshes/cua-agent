"""Durable multi-turn session memory for the Windows client.

Each finished task is recorded as an episode (task, answer, files, tools).
Recent episodes are injected into the system prompt; when the list grows past
max_episodes, older ones are compressed into a rolling summary by the model.

The file is plain JSON so it can be inspected/removed by the user.
"""
import json
import os
import time


class SessionMemory:
    def __init__(
        self,
        path: str,
        enabled: bool = True,
        max_episodes: int = 12,
        keep_recent: int = 8,
    ):
        self.path = os.path.abspath(path)
        self.enabled = enabled
        self.max_episodes = max(1, max_episodes)
        self.keep_recent = max(1, keep_recent)
        self.summary = ""
        self.episodes = []
        if enabled:
            self._load()

    # ---- persistence ----------------------------------------------
    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, ValueError):
            return
        self.summary = data.get("summary") or ""
        eps = data.get("episodes") or []
        self.episodes = [e for e in eps if isinstance(e, dict)]

    def save(self):
        if not self.enabled:
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        payload = {
            "version": 1,
            "summary": self.summary,
            "episodes": self.episodes,
        }
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    # ---- recording ------------------------------------------------
    def add(self, task: str, answer: str, files=None, tools=None):
        if not self.enabled:
            return
        self.episodes.append({
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "task": (task or "").strip(),
            "answer": (answer or "").strip(),
            "files": sorted(set(files or [])),
            "tools": sorted(set(tools or [])),
        })
        self.save()

    def clear(self):
        self.summary = ""
        self.episodes = []
        self.save()

    # ---- prompt rendering -----------------------------------------
    def render(
        self,
        max_items: int = 12,
        item_chars: int = 300,
        summary_chars: int = 2000,
    ) -> str:
        if not self.enabled:
            return ""
        lines = []
        if self.summary:
            lines.append("较早任务的摘要：")
            lines.append(self.summary[:summary_chars])
        if self.episodes:
            lines.append("最近任务：")
            for e in self.episodes[-max_items:]:
                task = (e.get("task") or "").replace("\n", " ").strip()
                answer = (e.get("answer") or "").replace("\n", " ").strip()
                if len(task) > item_chars:
                    task = task[:item_chars] + "…"
                if len(answer) > item_chars:
                    answer = answer[:item_chars] + "…"
                files = e.get("files") or []
                fs = ""
                if files:
                    fs = "；涉及文件：" + ", ".join(files[:5])
                lines.append(f"- [{e.get('time', '')}] 任务：{task} → 答案：{answer}{fs}")
        return "\n".join(lines)

    # ---- compaction ------------------------------------------------
    def maybe_compact(self, client, model: str, on_log=None):
        if not self.enabled or len(self.episodes) <= self.max_episodes:
            return
        old = self.episodes[:-self.keep_recent]
        try:
            payload = json.dumps(
                {"previous_summary": self.summary, "old_episodes": old},
                ensure_ascii=False,
            )
            resp = client.chat.completions.create(
                model=model,
                messages=[
                    {
                        "role": "system",
                        "content": (
                            "你是会话记忆压缩器。把旧的任务记录压缩成简洁的中文摘要，"
                            "保留：用户目标、达成的结果、重要文件路径或事实、未完成事项。"
                            "不要编造，不超过 600 字。"
                        ),
                    },
                    {"role": "user", "content": payload[:12000]},
                ],
                temperature=0.2,
                max_tokens=800,
            )
            summary = (resp.choices[0].message.content or "").strip()
            if summary:
                self.summary = summary[:2000]
                self.episodes = self.episodes[-self.keep_recent:]
                self.save()
                if on_log:
                    on_log(f"[memory] 已压缩 {len(old)} 条较早记录为摘要")
        except Exception as e:  # noqa: BLE001
            if on_log:
                on_log(f"[memory] 压缩失败，保留原始记录：{e}")
