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


def pane_context_for_session(session_id: str | None) -> tuple[str | None, str | None]:
    env_pane = store.clean_text(os.environ.get("HERDR_PANE_ID"))
    return store.resolve_pane_context_for_conversation(
        session_id,
        env_pane=env_pane,
        env_session=store.current_herdr_session(),
    )


def pane_for_session(session_id: str | None) -> str | None:
    pane, _herdr_session = pane_context_for_session(session_id)
    return pane


def handle_hook(payload: dict[str, object]) -> dict[str, object]:
    event = payload.get("hook_event_name") or ""
    session_id = store.clean_text(payload.get("session_id"))
    pane_id, herdr_session = pane_context_for_session(session_id)
    cwd = store.clean_text(payload.get("cwd"))

    if event == "SessionStart":
        if pane_id is not None:
            store.record_pane_session(pane_id, session_id, cwd, herdr_session=herdr_session)
        return {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": (
                    "In the main thread, call the waiting-on-you plugin's woy add tool when you need "
                    "an action or answer from the user and can keep working while they respond. "
                    "Call woy list with all: true to inspect open items across sessions before adding "
                    "an ask a peer agent may already have raised."
                ),
            }
        }

    if event == "UserPromptSubmit":
        if pane_id is not None:
            store.record_pane_session(pane_id, session_id, cwd, herdr_session=herdr_session)
        answers = store.drain_pending_answers(
            conversation_id=session_id,
            pane_id=pane_id,
            herdr_session=herdr_session,
        )
        notices = store.drain_notices(
            conversation_id=session_id,
            pane_id=pane_id,
            herdr_session=herdr_session,
        )
        context = "\n\n".join(message.text for message in [*answers, *notices])
        if context:
            return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}
        return {}

    if event == "Stop" and payload.get("stop_hook_active") is not True:
        answers = store.drain_pending_answers(
            conversation_id=session_id,
            pane_id=pane_id,
            herdr_session=herdr_session,
        )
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
