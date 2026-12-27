#!/usr/bin/env python3
"""Antigravity /statusline renderer for waiting-on-you."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import store  # noqa: E402

PEACH_BOLD = "\x1b[1;38;5;215m"
DIM = "\x1b[2m"
RESET = "\x1b[0m"


def render_statusline(payload: dict[str, object], *, shortcut: str = "prefix+y") -> str:
    conversation_id = store.clean_text(payload.get("conversation_id")) or store.clean_text(
        payload.get("session_id")
    )
    pane_id = store.resolve_client_pane(
        conversation_id,
        env_pane=os.environ.get("HERDR_PANE_ID"),
    )
    if pane_id is not None and conversation_id is not None:
        store.record_pane_session_if_changed(
            pane_id,
            conversation_id,
            store.clean_text(payload.get("cwd")),
        )
    items = store.list_items(
        pane_id=pane_id,
        conversation_id=conversation_id,
        all_panes=(pane_id is None and conversation_id is None),
    )
    if not items:
        return ""
    first = items[0]
    title = first.title
    if len(title) > 60:
        title = title[:57] + "..."
    return f"{PEACH_BOLD}{len(items)} waiting on you{RESET} {DIM}· {title} · {shortcut}{RESET}"


def main() -> int:
    raw = sys.stdin.read()
    try:
        parsed: object = json.loads(raw) if raw.strip() else {}
    except ValueError:
        parsed = {}
    payload = parsed if isinstance(parsed, dict) else {}
    shortcut = store.clean_text(os.environ.get("WAITING_ON_YOU_SHORTCUT")) or "prefix+y"
    line = render_statusline(payload, shortcut=shortcut)
    if line:
        sys.stdout.write(line + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
