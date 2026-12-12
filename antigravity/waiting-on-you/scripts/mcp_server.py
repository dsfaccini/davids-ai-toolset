#!/usr/bin/env python3
"""Minimal zero-dependency stdio MCP server for Antigravity waiting-on-you."""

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
SERVER_INFO: dict[str, str] = {"name": "waiting-on-you", "version": "0.2.0"}

TOOLS: list[dict[str, object]] = [
    {
        "name": "add",
        "description": (
            f'Put an action or a question for the user on the "{store.TITLE}" list, then keep working. '
            "Use it for anything you need from the user that does not block you right now: "
            "run a command, approve or merge something, plug in a device, pick between options, give a value. "
            "Chat text scrolls away while you keep working; the statusline and popup keep the item in view until answered. "
            "Use ask_question instead only when you cannot continue without the answer. "
            "Each option is a button. Without options or textAnswer, the item has a done action. "
            "Every item also accepts a note. A user message tells you when the user answers. "
            "Never ask for a secret this way: the answer lands in the transcript. "
            "Call resolve if you see the item done first, or it stops mattering. "
            "With watch, the item clears itself when that background task ends. "
            "With route, a pressed option with no note goes straight to the agent the route names. "
            "A system message on your next turn tells you how a watch ended, "
            "that the user dismissed an item without answering, or that an answer went through its route."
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
                    "description": "What the user needs to do it: the exact command, link or path. Markdown.",
                },
                "unblocks": {
                    "type": "string",
                    "description": "What you will do once it is answered.",
                },
                "options": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Choices the user picks one of.",
                },
                "textAnswer": {
                    "type": "boolean",
                    "description": "The answer is a typed value: no done button. Ignored when options are given.",
                },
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
            "Not needed after the user answers it."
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
        "description": f'List currently open items on the "{store.TITLE}" list for this session.',
        "inputSchema": {
            "type": "object",
            "properties": {},
        },
    },
]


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


def handle_tool_call(name: str, arguments: dict[str, object]) -> dict[str, object]:
    if name == "add":
        title = store.clean_text(arguments.get("title"))
        if title is None:
            return _text_result("title is required", is_error=True)
        options = store.clean_texts(arguments.get("options"))
        text_answer = options is None and arguments.get("textAnswer") is True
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
        route = store.clean_route(arguments.get("route"), options)
        if arguments.get("route") is not None and route is None:
            return _text_result(store.ROUTE_ERROR, is_error=True)
        poller = _watch_poller() if watch is not None else None
        item = store.add_item(
            title=title,
            detail=store.clean_text(arguments.get("detail")),
            unblocks=store.clean_text(arguments.get("unblocks")),
            options=options,
            text_answer=text_answer,
            watch=watch,
            dismiss_on=dismiss_on,
            watch_owner=poller.owner_id if poller is not None else None,
            route=route,
        )
        if poller is None:
            return _text_result(
                f"Added as {item.id}. Keep working; a message will tell you when the user answers it."
            )
        poller.start()
        return _text_result(
            f"Added as {item.id}, watching {watch}. "
            "Keep working; a message will tell you when the user answers it or the task ends."
        )

    if name == "resolve":
        item_id = store.clean_text(arguments.get("id"))
        if item_id is None:
            return _text_result("id is required", is_error=True)
        removed = store.resolve_item(item_id)
        if removed is None:
            return _text_result(f"no item {item_id} on the pane", is_error=True)
        return _text_result(f"Removed {removed.id}.")

    if name == "list":
        pane_id = store.clean_text(os.environ.get("HERDR_PANE_ID"))
        conv_id = store.clean_text(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
        items = store.list_items(
            pane_id=pane_id,
            conversation_id=conv_id,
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


def handle_request(message: dict[str, object]) -> dict[str, object] | None:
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
        return {"jsonrpc": "2.0", "id": msg_id, "result": {"tools": TOOLS}}

    if method == "tools/call":
        tool_name = store.clean_text(params.get("name")) or ""
        args_raw = params.get("arguments")
        args = args_raw if isinstance(args_raw, dict) else {}
        return {
            "jsonrpc": "2.0",
            "id": msg_id,
            "result": handle_tool_call(tool_name, args),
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
    signal.signal(signal.SIGTERM, _exit_on_signal)
    signal.signal(signal.SIGHUP, _exit_on_signal)
    try:
        while True:
            message, framing = _read_message()
            if message is None:
                return 0
            response = handle_request(message)
            if response is not None:
                _write_message(response, framing)
    finally:
        close_watch_poller()


if __name__ == "__main__":
    raise SystemExit(main())
