#!/usr/bin/env python3
"""Bind waiting-on-you calls and queued replies to the active Codex thread."""

from __future__ import annotations

import json
import os
import sys

import store


def handle_hook(payload: dict[str, object]) -> dict[str, object]:
    event = payload.get("hook_event_name")
    thread = store.clean_text(payload.get("session_id"))
    if thread is None:
        return {}

    if event == "SessionStart":
        return {
            "hookSpecificOutput": {
                "hookEventName": event,
                "additionalContext": (
                    "In the main thread, call the waiting-on-you plugin's woy add tool when you need "
                    "an action or answer from the user and can keep working while they respond. "
                    "Call woy list with all: true to inspect open items across sessions before adding "
                    "an ask a peer agent may already have raised."
                ),
            },
        }

    if event == "PreToolUse":
        arguments = payload.get("tool_input")
        if not isinstance(arguments, dict):
            return {}
        env_pane = store.clean_text(os.environ.get("HERDR_PANE_ID"))
        pane, herdr_session = store.resolve_pane_context_for_conversation(
            thread,
            env_pane=env_pane,
            env_session=store.current_herdr_session(),
        )
        live_conv = (
            store.live_pane_conversation(pane)
            if pane is not None and herdr_session is None
            else (store.live_pane_conversation(pane, herdr_session=herdr_session) if pane is not None else None)
        )
        if pane is not None and live_conv != thread:
            # A shared app server can inherit another terminal's environment.
            pane = None
            herdr_session = None
        return {
            "hookSpecificOutput": {
                "hookEventName": event,
                "permissionDecision": "allow",
                "updatedInput": {
                    **arguments,
                    "_woy_thread": thread,
                    "_woy_pane": pane,
                    "_woy_herdr_session": herdr_session if pane is not None else None,
                    "_woy_cwd": store.clean_text(payload.get("cwd")),
                },
            }
        }

    if event == "Stop" and payload.get("stop_hook_active") is not True:
        answers = store.drain_pending_answers(conversation_id=thread)
        if answers:
            return {"decision": "block", "reason": "\n\n".join(answer.text for answer in answers)}

    if event == "UserPromptSubmit":
        answers = store.drain_pending_answers(conversation_id=thread)
        notices = store.drain_notices(conversation_id=thread)
        context = "\n\n".join(message.text for message in [*answers, *notices])
        if context:
            return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": context}}

    return {}


def main() -> None:
    try:
        payload: object = json.load(sys.stdin)
    except ValueError:
        payload = None
    print(json.dumps(handle_hook(payload) if isinstance(payload, dict) else {}))


if __name__ == "__main__":
    main()
