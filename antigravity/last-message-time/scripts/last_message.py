#!/usr/bin/env python3
"""Report how long ago the last message in this agy conversation was sent.

agy has no live line above the prompt a plugin can draw, and its
SessionStart hook does not fire when a conversation is resumed (verified
2026-12-20), so this rides PreInvocation at invocationNum 0: the first
model call of a turn. When the last message before the current prompt is
over 15 minutes old, it injects one step carrying the line (markdown for
the IDE/App; the CLI hides injected rows, so statusline.py is the CLI
surface), once per last-message timestamp.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

STALE_SECONDS = 15 * 60
PRUNE_SECONDS = 30 * 86400


def _epoch(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _transcript_path(payload: dict[str, object]) -> Path | None:
    offered = payload.get("transcriptPath")
    if isinstance(offered, str) and offered and Path(offered).expanduser().exists():
        return Path(offered).expanduser()
    conversation_id = payload.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id:
        return None
    base = os.environ.get("ANTIGRAVITY_APP_DATA_DIR") or str(
        Path.home() / ".gemini" / "antigravity-cli"
    )
    brain = (
        Path(base).expanduser()
        / "brain"
        / conversation_id
        / ".system_generated"
        / "logs"
    )
    for name in ("transcript_full.jsonl", "transcript.jsonl"):
        candidate = brain / name
        if candidate.exists():
            return candidate
    return None


def _is_user_prompt(record: dict[str, object]) -> bool:
    return record.get("type") == "USER_INPUT" and record.get("source") == "USER_EXPLICIT"


def _is_message(record: dict[str, object]) -> bool:
    if _is_user_prompt(record):
        return True
    content = record.get("content")
    return (
        record.get("type") == "PLANNER_RESPONSE"
        and isinstance(content, str)
        and content != ""
    )


def _read_lines(path: Path, tail_bytes: int | None) -> list[str] | None:
    try:
        if tail_bytes is None:
            return path.read_text(encoding="utf-8", errors="ignore").splitlines()
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            if size > tail_bytes:
                handle.seek(size - tail_bytes)
                handle.readline()  # drop the partial first line
            else:
                handle.seek(0)
            return handle.read().decode("utf-8", errors="ignore").splitlines()
    except OSError:
        return None


def _last_message_epoch(
    path: Path, exclude_current_prompt: bool, tail_bytes: int | None = None
) -> float | None:
    lines = _read_lines(path, tail_bytes)
    if lines is None:
        return None
    records: list[dict[str, object]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    cutoff = len(records)
    if exclude_current_prompt:
        for index in range(len(records) - 1, -1, -1):
            if _is_user_prompt(records[index]):
                cutoff = index
                break
    last: float | None = None
    for record in records[:cutoff]:
        if _is_message(record):
            ts = _epoch(record.get("created_at"))
            if ts is not None:
                last = ts
    return last


def _state_path() -> Path:
    base = os.environ.get("PLUGIN_DATA")
    if base:
        return Path(base).expanduser() / "last-message-time.json"
    return Path.home() / ".local" / "state" / "last-message-time" / "state.json"


def _already_reported(conversation_id: str, epoch: float, now: float) -> bool:
    try:
        state: object = json.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    if not isinstance(state, dict):
        state = {}
    if state.get(conversation_id) == epoch:
        return True
    pruned = {
        key: value
        for key, value in state.items()
        if isinstance(key, str)
        and isinstance(value, (int, float))
        and not isinstance(value, bool)
        and value >= now - PRUNE_SECONDS
    }
    pruned[conversation_id] = epoch
    try:
        path = _state_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(pruned), encoding="utf-8")
    except OSError:
        pass
    return False


def _format_age(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def _label(epoch: float, age: float) -> str:
    when = datetime.fromtimestamp(epoch).astimezone()
    return f"Last message: {when:%a} {when.day} {when:%b}, {when:%H:%M} \u00b7 {_format_age(age)}"


def handle_hook(payload: dict[str, object], now: float | None = None) -> dict[str, object]:
    event = payload.get("hookEventName")
    if event not in ("SessionStart", "PreInvocation"):
        return {}
    if event == "PreInvocation":
        invocation = payload.get("invocationNum")
        if invocation is not None and invocation != 0:
            return {}
    conversation_id = payload.get("conversationId")
    if not isinstance(conversation_id, str) or not conversation_id:
        return {}
    path = _transcript_path(payload)
    if path is None:
        return {}
    last = _last_message_epoch(path, exclude_current_prompt=event == "PreInvocation")
    if last is None:
        return {}
    current = now if now is not None else datetime.now(timezone.utc).timestamp()
    age = current - last
    if age < STALE_SECONDS:
        return {}
    if _already_reported(conversation_id, last, current):
        return {}
    label = _label(last, age)
    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": label,
                    "metadata": {"user_markdown": label},
                }
            }
        ]
    }


def main() -> None:
    try:
        raw = sys.stdin.read()
        parsed: object = json.loads(raw) if raw.strip() else {}
    except ValueError:
        parsed = {}
    result: dict[str, object] = {}
    if isinstance(parsed, dict):
        try:
            result = handle_hook(parsed)
        except Exception:
            result = {}
    sys.stdout.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    main()
