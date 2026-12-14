"""Render the displayed Codex thread and its subagents in the terminal footer."""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from activity import codex_home, read_activity

URI = "ui://session-details/footer"
SNAPSHOT = "com.openai/codex-statusline-state"
MAX_SUBAGENTS = 12
TOOL = {
    "name": "statusline",
    "title": "Session details",
    "description": "Show the last message time and subagent details in the terminal footer.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {"openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": URI}]}},
}


class AppServer:
    """Read the Codex thread index through a local app-server connection."""

    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self.socket: socket.socket | None = None
        self.reader = None
        self.request_id = 0

    def request(self, method: str, params: dict) -> dict:
        if self.socket is None:
            parent, child = socket.socketpair()
            self.socket = parent
            parent.settimeout(1)
            self.reader = parent.makefile("rb")
            with child:
                self.process = subprocess.Popen(
                    ["codex", "app-server", "--stdio"],
                    stdin=child, stdout=child, stderr=subprocess.DEVNULL,
                    env={**os.environ, "CODEX_HOME": str(codex_home())},
                )
            self.request("initialize", {
                "clientInfo": {"name": "session-details", "version": "0.1.0"},
                "capabilities": {"experimentalApi": True},
            })
            self.send({"method": "initialized"})
        self.request_id += 1
        request_id = self.request_id
        self.send({"id": request_id, "method": method, "params": params})
        while self.reader is not None and (line := self.reader.readline()):
            reply = json.loads(line)
            if reply.get("id") == request_id:
                return reply.get("result") or {}
        raise OSError("Codex app-server closed its output")

    def send(self, message: dict) -> None:
        if self.socket is None:
            raise OSError("Codex app-server is disconnected")
        self.socket.sendall((json.dumps(message) + "\n").encode())

    def close(self) -> None:
        if self.reader is not None:
            self.reader.close()
            self.reader = None
        if self.socket is not None:
            self.socket.close()
            self.socket = None
        if self.process is not None:
            if self.process.poll() is None:
                self.process.kill()
            self.process.wait()
            self.process = None


def text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return "".join(char for char in value.strip().split("\n", 1)[0] if char.isprintable())[:180]


def row(label: str, color: str | None = None) -> dict:
    props: dict[str, object] = {"maxLines": 1}
    if color is not None:
        props["color"] = color
    return {"type": "text", "props": props, "children": [label]}


def age_label(timestamp: float, now: float) -> str:
    minutes = int((now - timestamp) // 60)
    if minutes < 15:
        return ""
    if minutes < 60:
        age = f"{minutes}m"
    elif minutes < 24 * 60:
        age = f"{minutes // 60}h"
    else:
        age = f"{minutes // (24 * 60)}d"
    local = datetime.fromtimestamp(timestamp).strftime("%a %d %b, %H:%M")
    return f"Last message: {local} · {age} ago"


class Statusline:
    def __init__(self, server: AppServer) -> None:
        self.server = server
        self.thread_id = ""
        self.children: list[dict] = []
        self.refresh_at = 0.0
        self.history_read = False
        self.historical_timestamp: float | None = None

    def render(self, state: dict, *, now: float) -> dict | None:
        thread = state.get("thread", {})
        identifier = text(thread.get("id"))
        if not identifier:
            return None
        if identifier != self.thread_id:
            self.thread_id = identifier
            self.children = []
            self.refresh_at = 0.0
            self.history_read = False
            self.historical_timestamp = None
        refresh = now >= self.refresh_at
        if refresh:
            self.refresh_at = now + 5
            try:
                filters = {
                    "ancestorThreadId": identifier, "sourceKinds": ["subAgentThreadSpawn"],
                    "useStateDbOnly": True, "limit": MAX_SUBAGENTS,
                }
                self.children = self.server.request("thread/list", filters).get("data", [])
                remaining = MAX_SUBAGENTS - len(self.children)
                if remaining > 0:
                    archived = self.server.request("thread/list", {
                        **filters, "archived": True, "limit": remaining,
                    })
                    self.children.extend(archived.get("data", []))
            except (OSError, ValueError):
                self.server.close()
        children = [(text(child.get("id")), child) for child in self.children]
        details = read_activity([identifier, *(child_id for child_id, _ in children)])
        timestamp, _, _ = details.get(identifier, (None, None, None))
        if timestamp is None and not self.history_read and refresh:
            try:
                history = self.server.request("thread/turns/list", {
                    "threadId": identifier, "limit": 1,
                })
                self.history_read = True
                if history.get("data"):
                    latest = history["data"][0]
                    completed = latest.get("completedAt") if latest.get("status") == "completed" else None
                    self.historical_timestamp = completed or latest.get("startedAt")
            except (OSError, ValueError):
                self.server.close()
        timestamp = timestamp if timestamp is not None else self.historical_timestamp

        model = text(thread.get("model", {}).get("display_name"))
        cwd = text(thread.get("workspace", {}).get("cwd"))
        project = Path(cwd).name if cwd else ""
        heading = " · ".join(filter(None, (model, project, text(thread.get("name")))))
        rows = [row(heading)] if heading else []
        if timestamp is not None and (label := age_label(timestamp, now)):
            rows.append(row(label, "status-metadata"))
        for child_id, child in children:
            _, tokens, request_model = details.get(child_id, (None, None, None))
            name = text(child.get("agentNickname") or child.get("agentRole") or child.get("name")) or "Subagent"
            count = f"{tokens:,} tokens" if tokens is not None else ""
            model = request_model or text(child.get("model"))
            preview = text(child.get("preview"))
            rows.append(row(" · ".join(filter(None, (name, model, count, preview)))))
        return {"type": "col", "props": {"gap": 0}, "children": rows} if rows else None


def respond(method: str, params: dict, statusline: Statusline) -> dict:
    if method == "initialize":
        return {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "session-details", "version": "0.1.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call" and params.get("name") == TOOL["name"]:
        return {"content": [{"type": "text", "text": f"The status line resource is {URI}."}]}
    if method == "resources/list":
        return {"resources": [{"name": "footer", "uri": URI, "mimeType": "application/json"}]}
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read" and params.get("uri") == URI:
        state = params.get("_meta", {}).get(SNAPSHOT, {})
        tree = statusline.render(state, now=time.time())
        return {"contents": [{"uri": URI, "mimeType": "application/json", "text": json.dumps(tree)}]}
    raise KeyError(method)


def main() -> None:
    server = AppServer()
    statusline = Statusline(server)
    try:
        for line in sys.stdin.buffer:
            reply: dict[str, object] = {"jsonrpc": "2.0", "id": None}
            try:
                request = json.loads(line)
                if not isinstance(request, dict) or not isinstance(request.get("method"), str):
                    reply["error"] = {"code": -32600, "message": "Invalid request"}
                elif "id" not in request:
                    continue
                else:
                    reply["id"] = request["id"]
                    reply["result"] = respond(request["method"], request.get("params", {}), statusline)
            except json.JSONDecodeError:
                reply["error"] = {"code": -32700, "message": "Parse error"}
            except KeyError:
                reply["error"] = {"code": -32601, "message": "Method not found"}
            except (TypeError, ValueError, AttributeError):
                reply["error"] = {"code": -32602, "message": "Invalid parameters"}
            print(json.dumps(reply), flush=True)
    finally:
        server.close()


if __name__ == "__main__":
    main()
