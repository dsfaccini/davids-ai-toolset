#!/usr/bin/env python3
"""Bind waiting-on-you to the active Muse session in this herdr pane.

Muse runs plugin hooks and MCP servers with a sanitized environment (no
HERDR_PANE_ID), so the pane is discovered by matching the hook payload's
session_id against `herdr agent list`. The MCP wrapper (mcp_woy.py) does the
same binding from MUSE_SESSION_ID.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import store

_PANE_CACHE: dict[str, str | None] = {}


def pane_from_agent_list(agents: object, session_id: str) -> str | None:
    """Find the pane whose registered agent session is session_id."""
    if not isinstance(agents, list):
        return None
    for agent in agents:
        if not isinstance(agent, dict):
            continue
        session = agent.get("agent_session")
        if isinstance(session, dict) and store.clean_text(session.get("value")) == session_id:
            return store.clean_text(agent.get("pane_id"))
    return None


def pane_for_session(session_id: str | None) -> str | None:
    env_pane = store.clean_text(os.environ.get("HERDR_PANE_ID"))
    if env_pane is not None:
        return env_pane
    if session_id is None:
        return None
    if session_id in _PANE_CACHE:
        return _PANE_CACHE[session_id]
    pane: str | None = None
    try:
        proc = subprocess.run(
            ["herdr", "agent", "list"], capture_output=True, text=True, timeout=5
        )
        data = json.loads(proc.stdout)
        agents = data.get("result", {}).get("agents") if isinstance(data, dict) else None
        pane = pane_from_agent_list(agents, session_id)
    except (OSError, ValueError, subprocess.SubprocessError):
        pane = None
    _PANE_CACHE[session_id] = pane
    return pane


def handle_hook(payload: dict[str, object]) -> dict[str, object]:
    event = payload.get("hook_event_name") or ""
    session_id = store.clean_text(payload.get("session_id"))
    pane_id = pane_for_session(session_id)
    cwd = store.clean_text(payload.get("cwd"))

    if event == "SessionStart":
        if pane_id is not None:
            store.record_pane_session(pane_id, session_id, cwd)
        return {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": (
                    "In the main thread, call the waiting-on-you plugin's woy add tool when you need "
                    "an action or answer from the user and can keep working while they respond."
                ),
            }
        }

    if event == "UserPromptSubmit":
        if pane_id is not None:
            store.record_pane_session(pane_id, session_id, cwd)
        answers = store.drain_pending_answers(conversation_id=session_id, pane_id=pane_id)
        notices = store.drain_notices(conversation_id=session_id, pane_id=pane_id)
        context = "\n\n".join(message.text for message in [*answers, *notices])
        if context:
            return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
        return {}

    if event == "Stop" and payload.get("stop_hook_active") is not True:
        answers = store.drain_pending_answers(conversation_id=session_id, pane_id=pane_id)
        if answers:
            return {"decision": "block", "reason": "\n\n".join(answer.text for answer in answers)}

    return {}


def main() -> None:
    try:
        payload: object = json.load(sys.stdin)
    except ValueError:
        payload = None
    result = handle_hook(payload) if isinstance(payload, dict) else {}
    sys.stdout.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    main()
