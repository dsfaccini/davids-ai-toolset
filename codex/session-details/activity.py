"""Keep thread timestamps and subagent usage from Codex hooks."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from contextlib import contextmanager
from pathlib import Path


def codex_home() -> Path:
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().absolute()


@contextmanager
def database(*, write: bool = False):
    path = codex_home() / "session-details.sqlite3"
    target = path if write else path.as_uri() + "?mode=ro"
    connection = sqlite3.connect(target, uri=not write, timeout=1)
    try:
        with connection:
            if write:
                connection.execute("""
                    CREATE TABLE IF NOT EXISTS threads (
                        id TEXT PRIMARY KEY,
                        message_at REAL,
                        input_tokens INTEGER,
                        output_tokens INTEGER,
                        model TEXT
                    )
                """)
            yield connection
    finally:
        connection.close()


def record(event: dict[str, object], now: float) -> None:
    name = event.get("hook_event_name")
    agent = event.get("agent_id")
    thread = agent or event.get("session_id")
    if not isinstance(thread, str) or not thread:
        return
    if name == "PostModelRequest":
        usage = event.get("token_usage")
        if not agent or event.get("kind") != "sampling" or not isinstance(usage, dict):
            return
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        model = event.get("model")
        if not all(type(count) is int and 0 <= count < 2**63 for count in (input_tokens, output_tokens)):
            return
        with database(write=True) as connection:
            connection.execute("""
                INSERT INTO threads (id, input_tokens, output_tokens, model) VALUES (?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET input_tokens = excluded.input_tokens,
                    output_tokens = coalesce(threads.output_tokens, 0) + excluded.output_tokens,
                    model = excluded.model
            """, (thread, input_tokens, output_tokens, model if isinstance(model, str) else None))
        return
    if name in ("Stop", "SubagentStop") and not event.get("last_assistant_message"):
        return
    if name in ("UserPromptSubmit", "SubagentStart", "Stop", "SubagentStop"):
        with database(write=True) as connection:
            connection.execute("""
                INSERT INTO threads (id, message_at) VALUES (?, ?)
                ON CONFLICT(id) DO UPDATE SET message_at =
                    max(coalesce(threads.message_at, 0), excluded.message_at)
            """, (thread, now))


def read_activity(thread_ids: list[str]) -> dict[str, tuple[float | None, int | None, str | None]]:
    if not thread_ids:
        return {}
    try:
        with database() as connection:
            placeholders = ", ".join("?" for _ in thread_ids)
            rows = connection.execute(
                f"SELECT id, message_at, input_tokens + output_tokens, model FROM threads WHERE id IN ({placeholders})",
                thread_ids,
            )
            return {thread: (timestamp, tokens, model) for thread, timestamp, tokens, model in rows}
    except (OSError, sqlite3.Error):
        return {}


def main() -> None:
    try:
        event = json.load(sys.stdin)
        if isinstance(event, dict):
            record(event, time.time())
    except (OSError, sqlite3.Error, ValueError):
        pass
    print("{}")


if __name__ == "__main__":
    main()
