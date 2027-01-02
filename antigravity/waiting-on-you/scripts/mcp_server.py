#!/usr/bin/env python3
"""Minimal zero-dependency stdio MCP server for waiting-on-you."""

from __future__ import annotations

import json
import os
import signal
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import agy_tasks  # noqa: E402
import store  # noqa: E402

PROTOCOL_VERSION = "2025-03-26"
SERVER_INFO: dict[str, str] = {"name": "waiting-on-you", "version": "0.3.0"}


def tools_for(codex: bool) -> list[dict[str, object]]:
    ask_guidance = (
        "You receive the answer at the end of the turn or on the next user prompt. "
        "Use this tool from the main thread."
        if codex
        else "The statusline and popup keep the item visible until answered. "
        "Use ask_question only when you cannot continue without the answer. "
        "With watch, the item clears itself when that background task ends. "
        "A message tells you when the user answers or how the watch ended."
    )
    watch_properties = {} if codex else {
        "watch": {
            "type": "string",
            "description": (
                "The task id run_command returned for a background command that ends once the item is "
                "done, such as `gh pr checks 42 --watch`: `<conversation id>/task-N`."
            ),
        },
        "dismissOn": {
            "type": "array",
            "items": {"type": "integer", "minimum": 0, "maximum": 255},
            "description": (
                "The exit codes of the watched command that clear the item. Omit to clear on any exit. "
                "Another exit code leaves the item open, marked with that code; "
                "a canceled task leaves it open, marked stopped."
            ),
        },
    }
    tools: list[dict[str, object]] = [
        {
            "name": "add",
            "description": (
                f'Put an action or question on the "{store.TITLE}" list and keep working. '
                "Use it when you can make progress while the user acts or answers. "
                "Options become buttons; set multiSelect to let the user pick multiple options before submitting. "
                "Without options or textAnswer, the item has a done action. "
                "With markdown, detail renders as Markdown in the pane; without it, detail shows as written. "
                "The user can add a note to any answer. Never ask for a secret because replies enter the transcript. "
                "Call resolve if the item is done or stops mattering. "
                "Checks open items across all sessions for likely duplicates and rejects matches unless allowDuplicate is true. "
                "With route, a pressed option with no note goes straight to the agent the route names. "
                "A notice on your next turn reports dismissals and relayed answers. " + ask_guidance
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "title": {
                        "type": "string",
                        "description": 'The action or question, one line. Example: "Plug in the SD card".',
                    },
                    "detail": {
                        "type": "string",
                        "description": "What the user needs to do it: the exact command, link or path. Shown as written unless markdown is set.",
                    },
                    "unblocks": {
                        "type": "string",
                        "description": "What you will do once it is answered.",
                    },
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Choices the user picks one of (or multiple when multiSelect is true).",
                    },
                    "multiSelect": {
                        "type": "boolean",
                        "description": "Allow the user to pick multiple options before submitting. Ignored when options are omitted.",
                    },
                    "textAnswer": {
                        "type": "boolean",
                        "description": "The answer is a typed value: no done button. Ignored when options are given.",
                    },
                    "markdown": {
                        "type": "boolean",
                        "description": (
                            "Render detail as Markdown in the pane: headings, lists, code, tables, links. "
                            "Leave it out and detail shows exactly as written."
                        ),
                    },
                    "allowDuplicate": {
                        "type": "boolean",
                        "description": (
                            "Set true to add the item even when an open item in this or another session "
                            "looks like a duplicate."
                        ),
                    },
                    **watch_properties,
                    "route": {
                        "type": "object",
                        "description": (
                            "Where a pressed option goes without you: the herdr agent that asked (agent), its own text "
                            "for the ask (ref), and optionally, per option, the instruction it gets with that answer "
                            "(followups). Needs options. Leave it out when the answer needs your judgment."
                        ),
                        "properties": {
                            "agent": {"type": "string"},
                            "ref": {"type": "string"},
                            "followups": {"type": "object", "additionalProperties": {"type": "string"}},
                        },
                        "required": ["agent", "ref"],
                    },
                },
                "required": ["title"],
            },
        },
        {
            "name": "resolve",
            "description": (
                f'Take an item off the "{store.TITLE}" list: you saw it done, or it no longer matters. '
                "Not needed after the user answers it. Only removes items owned by this session."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "The id add returned."},
                },
                "required": ["id"],
            },
        },
        {
            "name": "list",
            "description": (
                f'List currently open items on the "{store.TITLE}" list. '
                "By default returns only this session's open items; pass all: true to inspect open items across "
                "all sessions in the shared store, tagged with owning session, agent, and pane."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "all": {
                        "type": "boolean",
                        "description": (
                            "When true, list open items across all sessions in the shared store with owner metadata. "
                            "Defaults to false (this session only)."
                        ),
                    },
                },
            },
        },
    ]
    return tools


_WATCH_POLLER: store.WatchPoller | None = None


def _watch_poller() -> store.WatchPoller:
    global _WATCH_POLLER
    if _WATCH_POLLER is None:
        _WATCH_POLLER = store.WatchPoller(agy_tasks.TaskEnds())
    return _WATCH_POLLER


def close_watch_poller() -> None:
    """Stop polling this server's watches: those still running read as stopped, since the session is ending."""
    global _WATCH_POLLER
    poller, _WATCH_POLLER = _WATCH_POLLER, None
    if poller is not None:
        poller.close()


def _text_result(text: str, *, is_error: bool = False) -> dict[str, object]:
    result: dict[str, object] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return result


def handle_tool_call(name: str, arguments: dict[str, object], *, codex: bool = False) -> dict[str, object]:
    thread = store.clean_text(arguments.get("_woy_thread")) if codex else None
    if codex and thread is None:
        return _text_result("Trust the waiting-on-you hooks in Codex /hooks to bind this call to its thread.", is_error=True)

    bound: store.PendingToolCall | None = None
    if not codex and name in ("add", "resolve", "list"):
        match_key = (
            store.clean_text(arguments.get("title")) or ""
            if name == "add"
            else (store.clean_text(arguments.get("id")) or "" if name == "resolve" else "")
        )
        bound = store.pop_pending_tool_call(name, match_key)

    if name == "add":
        title = store.clean_text(arguments.get("title"))
        if title is None:
            return _text_result("title is required", is_error=True)
        options = store.clean_texts(arguments.get("options"))
        multi_select = options is not None and arguments.get("multiSelect") is True
        text_answer = options is None and arguments.get("textAnswer") is True
        if codex and ("watch" in arguments or "dismissOn" in arguments):
            return _text_result("Codex items do not support background watches.", is_error=True)
        watch = store.clean_text(arguments.get("watch"))
        if watch is not None and not agy_tasks.TASK_ID.fullmatch(watch):
            return _text_result(
                "watch must be the task id run_command returned for a background command, "
                "such as <conversation id>/task-12",
                is_error=True,
            )
        raw_codes = arguments.get("dismissOn")
        dismiss_on = store.clean_exit_codes(raw_codes)
        if raw_codes is not None and dismiss_on is None:
            return _text_result("dismissOn must be a non-empty list of exit codes 0-255", is_error=True)
        if dismiss_on is not None and watch is None:
            return _text_result("dismissOn needs watch", is_error=True)
        if arguments.get("route") is not None and multi_select:
            return _text_result(store.ROUTE_MULTI_SELECT_ERROR, is_error=True)
        route = store.clean_route(arguments.get("route"), options, multi_select=multi_select)
        if arguments.get("route") is not None and route is None:
            return _text_result(store.ROUTE_ERROR, is_error=True)
        poller = _watch_poller() if watch is not None else None
        if codex:
            conv_arg = thread
            pane_arg = store.clean_text(arguments.get("_woy_pane"))
            sess_arg = store.clean_text(arguments.get("_woy_herdr_session"))
            cwd_arg = store.clean_text(arguments.get("_woy_cwd"))
            use_env = False
        elif bound is not None:
            conv_arg = bound.conversation_id
            pane_arg = bound.pane_id
            sess_arg = bound.herdr_session
            cwd_arg = bound.cwd
            use_env = False
        else:
            conv_arg = None
            pane_arg = None
            sess_arg = None
            cwd_arg = None
            use_env = True
        allow_duplicate = arguments.get("allowDuplicate") is True
        try:
            item = store.add_item(
                title=title,
                detail=store.clean_text(arguments.get("detail")),
                unblocks=store.clean_text(arguments.get("unblocks")),
                options=options,
                multi_select=multi_select,
                text_answer=text_answer,
                markdown=arguments.get("markdown") is True,
                conversation_id=conv_arg,
                pane_id=pane_arg,
                herdr_session=sess_arg,
                cwd=cwd_arg,
                use_environment=use_env,
                watch=watch,
                dismiss_on=dismiss_on,
                watch_owner=poller.owner_id if poller is not None else None,
                route=route,
                check_duplicates=not allow_duplicate,
            )
        except store.DuplicateItemError as dup:
            caller_conv = conv_arg if not use_env else store.clean_text(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
            caller_pane = pane_arg if not use_env else store.clean_text(os.environ.get("HERDR_PANE_ID"))
            caller_sess = sess_arg if not use_env else store.current_herdr_session()
            return _text_result(
                store.format_duplicate_warning(
                    dup.matches,
                    current_conversation_id=caller_conv,
                    current_pane_id=caller_pane,
                    current_herdr_session=caller_sess,
                ),
                is_error=True,
            )
        if poller is None:
            return _text_result(f"Added as {item.id}. Keep working while the user answers.")
        poller.start()
        return _text_result(
            f"Added as {item.id}, watching {watch}. "
            "Keep working; a message will tell you when the user answers it or the task ends."
        )

    if name == "resolve":
        item_id = store.clean_text(arguments.get("id"))
        if item_id is None:
            return _text_result("id is required", is_error=True)
        if codex:
            conv_scope = thread
            pane_scope = None
            sess_scope = None
        elif bound is not None:
            conv_scope = bound.conversation_id
            pane_scope = bound.pane_id
            sess_scope = bound.herdr_session
        else:
            conv_scope = store.clean_text(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
            pane_scope = store.clean_text(os.environ.get("HERDR_PANE_ID"))
            sess_scope = store.current_herdr_session()
        removed = store.resolve_item(
            item_id,
            conversation_id=conv_scope,
            pane_id=pane_scope,
            herdr_session=sess_scope,
        )
        if removed is None:
            existing = store.find_open_entry(item_id)
            if existing is not None:
                owner = store.format_owner_tag(
                    existing.item,
                    harness=existing.harness,
                    current_conversation_id=conv_scope,
                    current_pane_id=pane_scope,
                    current_herdr_session=sess_scope,
                    agent_labels=store.live_agent_labels(),
                )
                return _text_result(
                    f"Item {item_id} belongs to another session ({owner}); "
                    "resolve only removes items owned by this session.",
                    is_error=True,
                )
            return _text_result(f"no item {item_id} on the pane", is_error=True)
        return _text_result(f"Removed {removed.id}.")

    if name == "list":
        if codex:
            pane_id = None
            sess_id = None
            conv_id = thread
        elif bound is not None:
            pane_id = bound.pane_id
            sess_id = bound.herdr_session
            conv_id = bound.conversation_id
        else:
            pane_id = store.clean_text(os.environ.get("HERDR_PANE_ID"))
            sess_id = store.current_herdr_session()
            conv_id = store.clean_text(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
        if arguments.get("all") is True:
            entries = store.list_all_open_entries()
            return _text_result(
                store.format_all_items_list(
                    entries,
                    current_conversation_id=conv_id,
                    current_pane_id=pane_id,
                    current_herdr_session=sess_id,
                )
            )
        items = store.list_items(
            pane_id=pane_id,
            conversation_id=conv_id,
            herdr_session=sess_id,
            all_panes=(pane_id is None and conv_id is None),
        )
        if not items:
            return _text_result("Nothing waiting on you.")
        lines: list[str] = []
        for item in items:
            watch_line = store.watch_status_line(item)
            lines.append(f"- [{item.id}] {item.title}" + (f" ({watch_line})" if watch_line else ""))
        return _text_result("\n".join(lines))

    return _text_result(f"unknown tool: {name}", is_error=True)


def handle_request(message: dict[str, object], *, codex: bool = False) -> dict[str, object] | None:
    method = message.get("method")
    msg_id = message.get("id")
    params_raw = message.get("params")
    params = params_raw if isinstance(params_raw, dict) else {}

    if not isinstance(method, str):
        return None

    # Notifications have no id and receive no response.
    if msg_id is None:
        return None

    if method == "initialize":
        req_ver = store.clean_text(params.get("protocolVersion"))
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": {
                "protocolVersion": req_ver or PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "ping":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {}}

    if method == "tools/list":
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": tools_for(codex)}}

    if method == "tools/call":
        tool_name = store.clean_text(params.get("name")) or ""
        args_raw = params.get("arguments")
        args = args_raw if isinstance(args_raw, dict) else {}
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": handle_tool_call(tool_name, args, codex=codex),
        }

    return {
        "jsonrpc": "2.0",
        "id": msg_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def _read_message() -> tuple[dict[str, object] | None, str]:
    """Read one JSON-RPC message (supports both NDJSON and Content-Length framing)."""
    stream = sys.stdin.buffer
    while True:
        line_bytes = stream.readline()
        if not line_bytes:
            return None, "ndjson"
        stripped = line_bytes.strip()
        if not stripped:
            continue
        if stripped.startswith(b"{"):
            try:
                parsed: object = json.loads(stripped.decode("utf-8"))
            except ValueError:
                continue
            if isinstance(parsed, dict):
                return parsed, "ndjson"
            continue
        # Content-Length header framing
        headers: dict[str, str] = {}
        header_line = line_bytes.decode("ascii", errors="replace").strip()
        while header_line:
            if ":" in header_line:
                k, v = header_line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
            next_bytes = stream.readline()
            if not next_bytes:
                return None, "content-length"
            header_line = next_bytes.decode("ascii", errors="replace").strip()
        length_str = headers.get("content-length")
        if length_str is None or not length_str.isdigit():
            continue
        body = stream.read(int(length_str))
        if not body:
            return None, "content-length"
        try:
            parsed_body: object = json.loads(body.decode("utf-8"))
        except ValueError:
            continue
        if isinstance(parsed_body, dict):
            return parsed_body, "content-length"


def _write_message(payload: dict[str, object], framing: str) -> None:
    encoded = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    out = sys.stdout.buffer
    if framing == "content-length":
        header = f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii")
        out.write(header + encoded)
    else:
        out.write(encoded + b"\n")
    out.flush()


def _exit_on_signal(_signum: int, _frame: object) -> None:
    raise SystemExit(0)


def main() -> int:
    codex = "--codex" in sys.argv[1:]
    signal.signal(signal.SIGTERM, _exit_on_signal)
    signal.signal(signal.SIGHUP, _exit_on_signal)
    try:
        while True:
            message, framing = _read_message()
            if message is None:
                return 0
            response = handle_request(message, codex=codex)
            if response is not None:
                _write_message(response, framing)
    finally:
        close_watch_poller()


if __name__ == "__main__":
    raise SystemExit(main())
