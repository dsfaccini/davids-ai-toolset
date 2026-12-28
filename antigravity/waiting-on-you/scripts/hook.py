#!/usr/bin/env python3
"""Antigravity lifecycle hook handler for waiting-on-you."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_tasks  # noqa: E402
import store  # noqa: E402

# How far before a watch was added a task-end message may have been written and still be read here.
_TASK_END_LOOKBACK_SECONDS = 60.0
_WOY_SERVER_RE = re.compile(r"waiting[-_]on[-_]you")
_TOOL_SUFFIX_RE = re.compile(r"(?:^|[/:._-])(add|resolve|list)$")


def _tool_call_name_and_key(payload: dict[str, object]) -> tuple[str, str] | None:
    tool_call = payload.get("toolCall")
    if isinstance(tool_call, dict):
        raw_name = store.clean_text(tool_call.get("name"))
        raw_args = tool_call.get("args")
    else:
        raw_name = store.clean_text(payload.get("tool_name"))
        raw_args = payload.get("tool_input")
    if raw_name is None:
        return None
    args = raw_args if isinstance(raw_args, dict) else {}
    if raw_name == "call_mcp_tool":
        server_name = store.clean_text(args.get("ServerName"))
        if server_name is None or _WOY_SERVER_RE.search(server_name) is None:
            return None
        tool = store.clean_text(args.get("ToolName"))
        if tool not in ("add", "resolve", "list"):
            return None
        nested = args.get("Arguments")
        if isinstance(nested, str):
            try:
                parsed: object = json.loads(nested)
            except ValueError:
                parsed = {}
            nested = parsed if isinstance(parsed, dict) else {}
        args = nested if isinstance(nested, dict) else {}
    else:
        match = _TOOL_SUFFIX_RE.search(raw_name)
        if match is None:
            return None
        tool = match.group(1)
    if tool == "add":
        return (tool, store.clean_text(args.get("title")) or "")
    if tool == "resolve":
        return (tool, store.clean_text(args.get("id")) or "")
    return (tool, "")


def handle_hook(payload: dict[str, object]) -> dict[str, object]:
    event = store.clean_text(payload.get("hookEventName")) or ""
    conversation_id = store.clean_text(payload.get("conversationId"))
    cwd = store.clean_text(payload.get("cwd"))

    if event == "PreToolUse":
        call_info = _tool_call_name_and_key(payload)
        if call_info is None:
            return {"decision": "allow"}
        pane_id, herdr_session = store.resolve_pane_context_for_conversation(
            conversation_id,
            env_pane=os.environ.get("HERDR_PANE_ID"),
            env_session=store.current_herdr_session(),
        )
        if pane_id is not None and not store.is_agy_subagent(conversation_id):
            store.record_pane_session(pane_id, conversation_id, cwd, herdr_session=herdr_session)
        if conversation_id is not None:
            tool, match_key = call_info
            store.record_pending_tool_call(
                tool,
                match_key,
                conversation_id=conversation_id,
                pane_id=pane_id,
                herdr_session=herdr_session,
                cwd=cwd,
            )
        return {"decision": "allow"}

    pane_id, herdr_session = store.resolve_pane_context_for_conversation(
        conversation_id,
        env_pane=os.environ.get("HERDR_PANE_ID"),
        env_session=store.current_herdr_session(),
    )
    subagent = store.is_agy_subagent(conversation_id)

    if event == "SessionStart":
        if pane_id is not None and not subagent:
            store.record_pane_session(pane_id, conversation_id, cwd, herdr_session=herdr_session)
        return {}

    if event == "PreInvocation":
        if pane_id is not None and not subagent:
            store.record_pane_session(pane_id, conversation_id, cwd, herdr_session=herdr_session)
        answers = store.drain_pending_answers(
            conversation_id=conversation_id,
            pane_id=pane_id,
            herdr_session=herdr_session,
        )
        if conversation_id is not None:
            # Antigravity wakes the agent as soon as a task ends, before the MCP server's next poll;
            # checking here puts the watch's notice in the same model call as the task's own message.
            watched = store.running_watches(conversation_id=conversation_id)
            if watched:
                since = min(item.created_at for item in watched) - _TASK_END_LOOKBACK_SECONDS
                store.apply_watch_ends(watched, agy_tasks.TaskEnds(since=since))
        # Notices (how a watch ended, a dismissal) ride along here only: Stop would start a turn for them.
        notices = store.drain_notices(
            conversation_id=conversation_id,
            pane_id=pane_id,
            herdr_session=herdr_session,
        )
        steps: list[dict[str, object]] = [{"userMessage": ans.text} for ans in answers]
        steps.extend({"systemMessage": {"systemMessage": notice.text}} for notice in notices)
        if not steps:
            return {}
        return {"injectSteps": steps}

    if event == "Stop":
        reason_code = store.clean_text(payload.get("terminationReason")) or ""
        if reason_code in ("USER_CANCELED", "ERROR"):
            return {}
        answers = store.drain_pending_answers(
            conversation_id=conversation_id,
            pane_id=pane_id,
            herdr_session=herdr_session,
        )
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
