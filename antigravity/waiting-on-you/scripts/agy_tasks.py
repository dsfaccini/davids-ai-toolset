#!/usr/bin/env python3
"""How Antigravity's background tasks ended, read from the messages Antigravity stores for each conversation.

`run_command` sent to the background tells the agent "Tool is running as a background task with task id:
<conversation id>/task-N". When the task ends, Antigravity sends the conversation a message and stores it as JSON in
`brain/<conversation id>/.system_generated/messages/`. Its `sender` is the task id, and its `content` starts
`Task id "<task id>" finished with result:` with a `Command exited with code N.` line, or
`Task id "<task id>" was canceled with result:`. A `system` message starting `[Notice] All your ... background tasks
have been stopped` ends every task of the conversation. No hook reports any of this, and the text is not a
documented format, so anything else reads as "still running".
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import store

TASK_ID = re.compile(r"[\w-]+/task-\d+")
_TASK_END = re.compile(r'Task id "(?P<task>[^"]+)" (?P<verb>.+?) with result:')
_EXIT_CODE = re.compile(r"^Command exited with code (-?\d+)\.\r?$", re.MULTILINE)
_ALL_STOPPED = re.compile(r"\[Notice\] All your .*background tasks have been stopped")


def brain_dir() -> Path:
    override = store.clean_text(os.environ.get("WAITING_ON_YOU_AGY_BRAIN_DIR"))
    if override is not None:
        return Path(override).expanduser()
    return Path.home() / ".gemini" / "antigravity-cli" / "brain"


def _timestamp(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    # Antigravity writes nanoseconds, which fromisoformat does not take.
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?Z", value)
    if match is None:
        return None
    fraction = (match.group(2) or ".0")[:7]
    return datetime.fromisoformat(f"{match.group(1)}{fraction}+00:00").timestamp()


@dataclass
class _Conversation:
    seen: set[str] = field(default_factory=set)
    ends: dict[str, store.WatchEnd] = field(default_factory=dict)
    all_stopped_at: list[float] = field(default_factory=list)


class TaskEnds:
    """Reads how a watched task ended; parses each stored message once.

    With `since`, it skips messages last written before that time, to keep a one-off check fast.
    """

    def __init__(self, *, since: float | None = None) -> None:
        self._conversations: dict[str, _Conversation] = {}
        self._since = since

    def __call__(self, item: store.WaitingItem) -> store.WatchEnd | None:
        if item.watch is None or not TASK_ID.fullmatch(item.watch):
            return store.WatchEnd(exit_code=None)
        conversation_id = item.watch.split("/", 1)[0]
        conversation = self._conversations.setdefault(conversation_id, _Conversation())
        messages = brain_dir() / conversation_id / ".system_generated" / "messages"
        try:
            entries = [entry for entry in os.scandir(messages) if entry.name.endswith(".json")]
        except FileNotFoundError:
            entries = []
        for entry in entries:
            if entry.name in conversation.seen:
                continue
            if self._since is not None and entry.stat().st_mtime < self._since:
                continue
            # A message caught mid-write does not parse yet; it is read again on the next check.
            if self._read(messages / entry.name, conversation):
                conversation.seen.add(entry.name)
        end = conversation.ends.get(item.watch)
        if end is not None:
            return end
        if any(stopped_at >= item.created_at for stopped_at in conversation.all_stopped_at):
            return store.WatchEnd(exit_code=None)
        return None

    def _read(self, path: Path, conversation: _Conversation) -> bool:
        """Record the message if it ends a task. Returns whether the file parsed."""
        try:
            raw: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(raw, dict):
            return True
        content = raw.get("content")
        if not isinstance(content, str):
            return True
        if raw.get("sender") == "system" and _ALL_STOPPED.match(content):
            stopped_at = _timestamp(raw.get("timestamp"))
            if stopped_at is not None:
                conversation.all_stopped_at.append(stopped_at)
            return True
        head = _TASK_END.match(content)
        if head is None or head.group("task") != raw.get("sender"):
            return True
        # The exit code line comes before the command's own output, which could hold a line like it.
        summary = content.split("\nCommand output:", 1)[0]
        code = _EXIT_CODE.search(summary) if head.group("verb") == "finished" else None
        conversation.ends[head.group("task")] = store.WatchEnd(exit_code=int(code.group(1)) if code else None)
        return True
