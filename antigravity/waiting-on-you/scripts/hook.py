#!/usr/bin/env python3
"""Antigravity lifecycle hook handler for waiting-on-you."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import store  # noqa: E402


def handle_hook(payload: dict[str, object]) -> dict[str, object]:
    event = store.clean_text(payload.get("hookEventName")) or ""
    conversation_id = store.clean_text(payload.get("conversationId"))
    cwd = store.clean_text(payload.get("cwd"))
    pane_id = store.clean_text(os.environ.get("HERDR_PANE_ID"))

    if event == "PreToolUse":
        store.record_pane_session(pane_id, conversation_id, cwd)
        return {"decision": "allow"}

    if event == "SessionStart":
        store.record_pane_session(pane_id, conversation_id, cwd)
        return {}

    if event == "PreInvocation":
        store.record_pane_session(pane_id, conversation_id, cwd)
        answers = store.drain_pending_answers(conversation_id=conversation_id, pane_id=pane_id)
        if not answers:
            return {}
        return {
            "injectSteps": [{"userMessage": ans.text} for ans in answers],
        }

    if event == "Stop":
        reason_code = store.clean_text(payload.get("terminationReason")) or ""
        if reason_code in ("USER_CANCELED", "ERROR"):
            return {}
        answers = store.drain_pending_answers(conversation_id=conversation_id, pane_id=pane_id)
        if not answers:
            return {}
        combined = "\n\n".join(ans.text for ans in answers)
        return {
            "decision": "continue",
            "reason": combined,
        }

    return {}


def main() -> int:
    raw = sys.stdin.read()
    try:
        parsed: object = json.loads(raw) if raw.strip() else {}
    except ValueError:
        parsed = {}
    payload = parsed if isinstance(parsed, dict) else {}
    result = handle_hook(payload)
    sys.stdout.write(json.dumps(result) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
