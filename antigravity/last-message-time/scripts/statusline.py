#!/usr/bin/env python3
"""Antigravity statusLine segment for last-message-time.

Reads the statusLine stdin JSON, finds the conversation transcript, and
prints one dim line when the last message in it is over 15 minutes old.
Prints nothing otherwise; every failure is silent. The CLI hides injected
hook rows, so this row under the prompt is the CLI surface.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import last_message  # noqa: E402

DIM = "\x1b[38;5;245m"
RESET = "\x1b[0m"
TAIL_BYTES = 512_000


def handle(payload: dict[str, object], now: float | None = None) -> str:
    conversation_id = (
        payload.get("conversation_id")
        or payload.get("conversationId")
        or payload.get("session_id")
    )
    if not isinstance(conversation_id, str) or not conversation_id:
        return ""
    path = last_message._transcript_path({"conversationId": conversation_id})
    if path is None:
        return ""
    last = last_message._last_message_epoch(
        path, exclude_current_prompt=False, tail_bytes=TAIL_BYTES
    )
    if last is None:
        last = last_message._last_message_epoch(
            path, exclude_current_prompt=False
        )
    if last is None:
        return ""
    current = now if now is not None else datetime.now(timezone.utc).timestamp()
    age = current - last
    if age < last_message.STALE_SECONDS:
        return ""
    return f"{DIM}{last_message._label(last, age)}{RESET}"


def main() -> None:
    try:
        raw = sys.stdin.read()
        parsed: object = json.loads(raw) if raw.strip() else {}
    except ValueError:
        parsed = {}
    line = ""
    if isinstance(parsed, dict):
        try:
            line = handle(parsed)
        except Exception:
            line = ""
    if line:
        sys.stdout.write(line + "\n")


if __name__ == "__main__":
    main()
