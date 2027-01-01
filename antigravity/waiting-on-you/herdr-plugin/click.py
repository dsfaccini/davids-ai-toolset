#!/usr/bin/env python3
"""Open or close the waiting-on-you pane for a Ctrl+clicked `woy:` link in herdr."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path

PLUGIN_ID = "davids-ai-toolset.waiting-on-you"


def popup_pids(process_info: object) -> list[int]:
    """The popup TUI processes in a `herdr pane process-info` reply. Any program can print a `woy:close` link,
    so a pane running something else must yield none."""
    node = process_info
    for key in ("result", "process_info", "foreground_processes"):
        node = node.get(key) if isinstance(node, dict) else None
    pids: list[int] = []
    for process in node if isinstance(node, list) else []:
        if not isinstance(process, dict):
            continue
        argv, pid = process.get("argv"), process.get("pid")
        if not isinstance(argv, list) or not isinstance(pid, int) or len(argv) < 2:
            continue
        script = Path(str(argv[1]))
        if script.name == "popup.py" and script.parent.name == "scripts":
            pids.append(pid)
    return pids


def main(argv: list[str]) -> int:
    herdr = os.environ.get("HERDR_BIN_PATH") or "herdr"
    pane = os.environ.get("HERDR_PANE_ID")
    if argv not in (["open"], ["close"]) or not pane:
        print("usage: click.py open|close, with HERDR_PANE_ID set", file=sys.stderr)
        return 2
    if argv == ["open"]:
        return subprocess.run(
            [herdr, "plugin", "pane", "open", "--plugin", PLUGIN_ID, "--entrypoint", "popup",
             "--env", f"HERDR_ACTIVE_PANE_ID={pane}", "--focus"],
            check=False,
        ).returncode
    reply = subprocess.run(
        [herdr, "pane", "process-info", "--pane", pane], capture_output=True, text=True, check=False
    )
    try:
        pids = popup_pids(json.loads(reply.stdout))
    except ValueError:
        pids = []
    if not pids:
        print(f"no waiting-on-you popup in pane {pane}", file=sys.stderr)
        return 1
    for pid in pids:
        os.kill(pid, signal.SIGTERM)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
