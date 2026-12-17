#!/usr/bin/env python3
"""Report how long ago the last message in this Muse session was sent.

Muse has no live footer line a plugin can draw into, so this SessionStart
approximation injects one context line when the resumed session's last
recorded activity is over 15 minutes old, and stays silent otherwise.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

STALE_SECONDS = 15 * 60


def _transcript_path(session_id: str) -> Path | None:
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    root = Path(base).expanduser() / "muse" / "sessions"
    if not root.exists():
        return None
    hits = sorted(root.glob(f"**/{session_id}/session.jsonl"))
    return hits[-1] if hits else None


def _epoch(value: object) -> float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
    elif isinstance(value, str):
        try:
            ts = datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    else:
        return None
    # Muse records epoch microseconds; tolerate seconds and milliseconds too.
    while ts > 4_102_444_800:  # past year 2100 in seconds: scale down
        ts /= 1000.0
    return ts


def _last_recorded_at(path: Path) -> float | None:
    last: float | None = None
    try:
        lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return None
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            ts = _epoch(record.get("recorded_at"))
            if ts is not None:
                last = ts
    return last


def _format_age(seconds: float) -> str:
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}m ago"
    hours = minutes // 60
    if hours < 48:
        return f"{hours}h ago"
    return f"{hours // 24}d ago"


def handle_hook(payload: dict[str, object], now: float | None = None) -> dict[str, object]:
    if payload.get("hook_event_name") != "SessionStart":
        return {}
    session_id = payload.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        return {}
    path = _transcript_path(session_id)
    if path is None:
        return {}
    last = _last_recorded_at(path)
    if last is None:
        return {}
    current = now if now is not None else datetime.now(timezone.utc).timestamp()
    age = current - last
    if age < STALE_SECONDS:
        return {}
    when = datetime.fromtimestamp(last).astimezone()
    label = f"Last message: {when:%a} {when.day} {when:%b}, {when:%H:%M} \u00b7 {_format_age(age)}"
    return {
        "hookSpecificOutput": {
            "hookEventName": "SessionStart",
            "additionalContext": label,
        }
    }


def main() -> None:
    try:
        payload: object = json.load(sys.stdin)
    except ValueError:
        payload = None
    result = handle_hook(payload) if isinstance(payload, dict) else {}
    sys.stdout.write(json.dumps(result) + "\n")


if __name__ == "__main__":
    main()
