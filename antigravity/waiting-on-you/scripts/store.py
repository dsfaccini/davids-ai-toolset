#!/usr/bin/env python3
"""Persistent state store, herdr metadata sync, answer delivery, and watched background tasks for waiting-on-you."""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import secrets
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

SAVED_FOR_SECONDS = 30 * 24 * 60 * 60
# A note longer than this goes to a file in replies_dir() instead of the agent's context; the
# reply the agent reads names the file, and the agent reads it there when it needs the text.
NOTE_OVERFLOW_CHARS = 4000
TITLE = "Waiting on you"
HERDR_SOURCE = "waiting-on-you"
HERDR_TOKEN = "waiting_on_you"

WATCH_RUNNING = "running"
WATCH_EXITED = "exited"
WATCH_STOPPED = "stopped"
WATCH_POLL_SECONDS = 1.0
PENDING_TOOL_CALL_TTL_SECONDS = 30.0
_LOGGER = logging.getLogger("waiting-on-you")
# A shell reports a job killed by one of these signals as exit code 128 + the signal number.
_KILLED_EXIT_CODES = frozenset(128 + sig for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGKILL, signal.SIGTERM))


ROUTE_ERROR = "route needs options, and an agent and a ref that are not empty"


@dataclass(frozen=True)
class Route:
    """Where a pressed option goes without the agent: the herdr agent that asked, its own text for the ask, and the
    instruction sent with each option's answer."""

    agent: str
    ref: str
    followups: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {"agent": self.agent, "ref": self.ref}
        if self.followups:
            data["followups"] = dict(self.followups)
        return data


@dataclass(frozen=True)
class WaitingItem:
    id: str
    title: str
    detail: str | None = None
    unblocks: str | None = None
    options: tuple[str, ...] | None = None
    text_answer: bool = False
    markdown: bool = False
    created_at: float = 0.0
    pane_id: str | None = None
    conversation_id: str | None = None
    cwd: str | None = None
    watch: str | None = None
    dismiss_on: tuple[int, ...] | None = None
    watch_state: str | None = None
    watch_exit_code: int | None = None
    watch_owner: str | None = None
    route: Route | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "id": self.id,
            "title": self.title,
            "createdAt": self.created_at,
        }
        if self.detail is not None:
            data["detail"] = self.detail
        if self.unblocks is not None:
            data["unblocks"] = self.unblocks
        if self.options is not None:
            data["options"] = list(self.options)
        if self.text_answer:
            data["textAnswer"] = True
        if self.markdown:
            data["markdown"] = True
        if self.pane_id is not None:
            data["paneId"] = self.pane_id
        if self.conversation_id is not None:
            data["conversationId"] = self.conversation_id
        if self.cwd is not None:
            data["cwd"] = self.cwd
        if self.watch is not None:
            data["watch"] = self.watch
        if self.dismiss_on is not None:
            data["dismissOn"] = list(self.dismiss_on)
        if self.watch_state is not None:
            data["watchState"] = self.watch_state
        if self.watch_exit_code is not None:
            data["watchExitCode"] = self.watch_exit_code
        if self.watch_owner is not None:
            data["watchOwner"] = self.watch_owner
        if self.route is not None:
            data["route"] = self.route.to_dict()
        return data

    @classmethod
    def from_dict(cls, raw: object) -> WaitingItem | None:
        if not isinstance(raw, dict):
            return None
        item_id = clean_text(raw.get("id"))
        title = clean_text(raw.get("title"))
        if item_id is None or title is None:
            return None
        options = clean_texts(raw.get("options"))
        created_raw = raw.get("createdAt")
        created_at = float(created_raw) if isinstance(created_raw, (int, float)) else 0.0
        watch = clean_text(raw.get("watch"))
        return cls(
            id=item_id,
            title=title,
            detail=clean_text(raw.get("detail")),
            unblocks=clean_text(raw.get("unblocks")),
            options=options,
            text_answer=(options is None and raw.get("textAnswer") is True),
            markdown=(raw.get("markdown") is True),
            created_at=created_at,
            pane_id=clean_text(raw.get("paneId")),
            conversation_id=clean_text(raw.get("conversationId")),
            cwd=clean_text(raw.get("cwd")),
            watch=watch,
            dismiss_on=clean_exit_codes(raw.get("dismissOn")) if watch is not None else None,
            watch_state=clean_text(raw.get("watchState")) if watch is not None else None,
            watch_exit_code=clean_exit_code(raw.get("watchExitCode")),
            watch_owner=clean_text(raw.get("watchOwner")),
            route=clean_route(raw.get("route"), options),
        )


def created_line(item: WaitingItem) -> str | None:
    """When the item was added, in local time to the minute; None for an item stored without that time."""
    if item.created_at <= 0:
        return None
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(item.created_at))


@dataclass(frozen=True)
class PendingAnswer:
    id: str
    text: str
    created_at: float
    pane_id: str | None = None
    conversation_id: str | None = None
    cwd: str | None = None
    images: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "id": self.id,
            "text": self.text,
            "createdAt": self.created_at,
        }
        if self.pane_id is not None:
            data["paneId"] = self.pane_id
        if self.conversation_id is not None:
            data["conversationId"] = self.conversation_id
        if self.cwd is not None:
            data["cwd"] = self.cwd
        if self.images:
            data["images"] = list(self.images)
        return data

    @classmethod
    def from_dict(cls, raw: object) -> PendingAnswer | None:
        if not isinstance(raw, dict):
            return None
        item_id = clean_text(raw.get("id"))
        text = clean_text(raw.get("text"))
        if item_id is None or text is None:
            return None
        created_raw = raw.get("createdAt")
        created_at = float(created_raw) if isinstance(created_raw, (int, float)) else 0.0
        return cls(
            id=item_id,
            text=text,
            created_at=created_at,
            pane_id=clean_text(raw.get("paneId")),
            conversation_id=clean_text(raw.get("conversationId")),
            cwd=clean_text(raw.get("cwd")),
            images=clean_texts(raw.get("images")) or (),
        )


@dataclass(frozen=True)
class PendingNotice:
    """Something the agent learns on its next turn, such as how a watch ended; delivering it never starts a turn."""

    id: str
    text: str
    created_at: float
    pane_id: str | None = None
    conversation_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "id": self.id,
            "text": self.text,
            "createdAt": self.created_at,
        }
        if self.pane_id is not None:
            data["paneId"] = self.pane_id
        if self.conversation_id is not None:
            data["conversationId"] = self.conversation_id
        return data

    @classmethod
    def from_dict(cls, raw: object) -> PendingNotice | None:
        if not isinstance(raw, dict):
            return None
        item_id = clean_text(raw.get("id"))
        text = clean_text(raw.get("text"))
        if item_id is None or text is None:
            return None
        created_raw = raw.get("createdAt")
        created_at = float(created_raw) if isinstance(created_raw, (int, float)) else 0.0
        return cls(
            id=item_id,
            text=text,
            created_at=created_at,
            pane_id=clean_text(raw.get("paneId")),
            conversation_id=clean_text(raw.get("conversationId")),
        )


@dataclass(frozen=True)
class PendingToolCall:
    """Short-lived caller context written by PreToolUse so a shared-server MCP process binds to the caller."""

    tool: str
    match_key: str
    created_at: float
    conversation_id: str | None = None
    pane_id: str | None = None
    cwd: str | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "tool": self.tool,
            "matchKey": self.match_key,
            "createdAt": self.created_at,
        }
        if self.conversation_id is not None:
            data["conversationId"] = self.conversation_id
        if self.pane_id is not None:
            data["paneId"] = self.pane_id
        if self.cwd is not None:
            data["cwd"] = self.cwd
        return data

    @classmethod
    def from_dict(cls, raw: object) -> PendingToolCall | None:
        if not isinstance(raw, dict):
            return None
        tool = clean_text(raw.get("tool"))
        if tool is None:
            return None
        match_raw = raw.get("matchKey")
        match_key = clean_text(match_raw) or "" if isinstance(match_raw, str) else ""
        created_raw = raw.get("createdAt")
        created_at = float(created_raw) if isinstance(created_raw, (int, float)) else 0.0
        return cls(
            tool=tool,
            match_key=match_key,
            created_at=created_at,
            conversation_id=clean_text(raw.get("conversationId")),
            pane_id=clean_text(raw.get("paneId")),
            cwd=clean_text(raw.get("cwd")),
        )


@dataclass
class StoreState:
    items: list[WaitingItem]
    pending_answers: list[PendingAnswer]
    pane_sessions: dict[str, dict[str, str]]
    pending_notices: list[PendingNotice]
    drafts: dict[str, tuple[tuple[str, ...], tuple[str, ...]]]
    pending_tool_calls: list[PendingToolCall]


def clean_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    # Drop C0 controls except tab/newline, and DEL: item text is rendered to a terminal, and a raw ESC or BEL
    # in it would reach the terminal as an escape sequence (an OSC 52 clipboard write smuggled in a link URL).
    stripped = "".join(
        ch for ch in value if ch in "\t\n" or (ord(ch) >= 0x20 and ord(ch) != 0x7F)
    ).strip()
    return stripped if stripped else None


def clean_texts(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list):
        return None
    out: list[str] = []
    for entry in value:
        cleaned = clean_text(entry)
        if cleaned is not None:
            out.append(cleaned)
    return tuple(out) if out else None


def _clean_notes(value: str | Sequence[str] | None) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        cleaned = clean_text(value)
        return (cleaned,) if cleaned is not None else ()
    out: list[str] = []
    for entry in value:
        cleaned = clean_text(entry)
        if cleaned is not None:
            out.append(cleaned)
    return tuple(out)


def _format_bullet_notes(notes: tuple[str, ...]) -> str:
    return "\n".join("- " + entry.replace("\n", "\n  ") for entry in notes)


def clean_route(value: object, options: tuple[str, ...] | None) -> Route | None:
    """A route with an agent and a ref, on an item with options, keeping the followups of those options only."""
    if not isinstance(value, dict) or options is None:
        return None
    agent = clean_text(value.get("agent"))
    ref = clean_text(value.get("ref"))
    if agent is None or ref is None:
        return None
    raw = value.get("followups")
    followups = tuple(
        (option, followup)
        for option in options
        if isinstance(raw, dict) and (followup := clean_text(raw.get(option))) is not None
    )
    return Route(agent=agent, ref=ref, followups=followups)


def clean_exit_code(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 255:
        return None
    return value


def clean_exit_codes(value: object) -> tuple[int, ...] | None:
    """A non-empty list of exit codes 0-255 as a tuple, else None."""
    if not isinstance(value, list) or not value:
        return None
    codes: list[int] = []
    for entry in value:
        code = clean_exit_code(entry)
        if code is None:
            return None
        if code not in codes:
            codes.append(code)
    return tuple(codes)


def state_file_path() -> Path:
    override = clean_text(os.environ.get("WAITING_ON_YOU_STATE_FILE"))
    if override is not None:
        return Path(override).expanduser()
    xdg_state = clean_text(os.environ.get("XDG_STATE_HOME"))
    base = Path(xdg_state).expanduser() if xdg_state is not None else Path.home() / ".local" / "state"
    return base / "waiting-on-you" / "antigravity.json"


def images_dir() -> Path:
    return state_file_path().parent / "images"


def replies_dir() -> Path:
    return state_file_path().parent / "replies"


def _empty_state() -> StoreState:
    return StoreState(
        items=[],
        pending_answers=[],
        pane_sessions={},
        pending_notices=[],
        drafts={},
        pending_tool_calls=[],
    )


def _load_unlocked(path: Path, now: float) -> StoreState:
    if not path.exists():
        return _empty_state()
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return _empty_state()
    if not isinstance(raw, dict):
        return _empty_state()

    cutoff = now - SAVED_FOR_SECONDS
    items: list[WaitingItem] = []
    raw_items = raw.get("items")
    if isinstance(raw_items, list):
        for entry in raw_items:
            parsed = WaitingItem.from_dict(entry)
            if parsed is not None and (parsed.created_at == 0.0 or parsed.created_at >= cutoff):
                items.append(parsed)

    pending: list[PendingAnswer] = []
    raw_pending = raw.get("pendingAnswers")
    if isinstance(raw_pending, list):
        for entry in raw_pending:
            parsed_ans = PendingAnswer.from_dict(entry)
            if parsed_ans is not None and (parsed_ans.created_at == 0.0 or parsed_ans.created_at >= cutoff):
                pending.append(parsed_ans)

    notices: list[PendingNotice] = []
    raw_notices = raw.get("pendingNotices")
    if isinstance(raw_notices, list):
        for entry in raw_notices:
            parsed_notice = PendingNotice.from_dict(entry)
            if parsed_notice is not None and (parsed_notice.created_at == 0.0 or parsed_notice.created_at >= cutoff):
                notices.append(parsed_notice)

    pane_sessions: dict[str, dict[str, str]] = {}
    raw_sessions = raw.get("paneSessions")
    if isinstance(raw_sessions, dict):
        for pane_key, session_val in raw_sessions.items():
            if not isinstance(pane_key, str) or not isinstance(session_val, dict):
                continue
            entry_map: dict[str, str] = {}
            for k in ("conversationId", "cwd"):
                v = clean_text(session_val.get(k))
                if v is not None:
                    entry_map[k] = v
            if entry_map:
                pane_sessions[pane_key] = entry_map

    # Drafts (typed-but-unsent notes and images) belong to open items only;
    # one whose item has left, or expired with it, drops here.
    drafts: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    raw_drafts = raw.get("drafts")
    if isinstance(raw_drafts, dict):
        item_ids = {item.id for item in items}
        for draft_id, draft_value in raw_drafts.items():
            if not isinstance(draft_id, str) or draft_id not in item_ids or not isinstance(draft_value, dict):
                continue
            raw_notes = draft_value.get("notes")
            if isinstance(raw_notes, list):
                draft_notes = clean_texts(raw_notes) or ()
            else:
                legacy_note = clean_text(draft_value.get("note"))
                draft_notes = (legacy_note,) if legacy_note is not None else ()
            draft_images = clean_texts(draft_value.get("images")) or ()
            if draft_notes or draft_images:
                drafts[draft_id] = (draft_notes, draft_images)

    pending_tool_calls: list[PendingToolCall] = []
    call_cutoff = now - PENDING_TOOL_CALL_TTL_SECONDS
    raw_calls = raw.get("pendingToolCalls")
    if isinstance(raw_calls, list):
        for entry in raw_calls:
            parsed_call = PendingToolCall.from_dict(entry)
            if parsed_call is not None and parsed_call.created_at >= call_cutoff:
                pending_tool_calls.append(parsed_call)

    return StoreState(
        items=items,
        pending_answers=pending,
        pane_sessions=pane_sessions,
        pending_notices=notices,
        drafts=drafts,
        pending_tool_calls=pending_tool_calls,
    )


def _save_unlocked(path: Path, state: StoreState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "version": 1,
        "items": [item.to_dict() for item in state.items],
        "pendingAnswers": [ans.to_dict() for ans in state.pending_answers],
        "pendingNotices": [notice.to_dict() for notice in state.pending_notices],
        "paneSessions": state.pane_sessions,
        "drafts": {
            draft_id: {
                **({"notes": list(draft_notes)} if draft_notes else {}),
                **(
                    {"note": draft_notes[0] if len(draft_notes) == 1 else _format_bullet_notes(draft_notes)}
                    if draft_notes
                    else {}
                ),
                **({"images": list(draft_images)} if draft_images else {}),
            }
            for draft_id, (draft_notes, draft_images) in state.drafts.items()
        },
    }
    if state.pending_tool_calls:
        payload["pendingToolCalls"] = [call.to_dict() for call in state.pending_tool_calls]
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{secrets.token_hex(4)}")
    tmp.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


@contextlib.contextmanager
def _locked_state(now: float | None = None) -> Iterator[tuple[Path, StoreState]]:
    path = state_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            current_time = time.time() if now is None else now
            state = _load_unlocked(path, current_time)
            yield path, state
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _herdr_bin() -> str | None:
    if os.environ.get("WAITING_ON_YOU_SKIP_HERDR") == "1":
        return None
    env_bin = clean_text(os.environ.get("HERDR_BIN_PATH"))
    if env_bin is not None and Path(env_bin).is_file():
        return env_bin
    return shutil.which("herdr")


def sync_herdr_pane(pane_id: str | None, open_count: int) -> None:
    if pane_id is None:
        return
    herdr = _herdr_bin()
    if herdr is None:
        return
    cmd = [herdr, "pane", "report-metadata", pane_id, "--source", HERDR_SOURCE]
    if open_count > 0:
        cmd.extend(["--token", f"{HERDR_TOKEN}={open_count}"])
    else:
        cmd.extend(["--clear-token", HERDR_TOKEN])
    try:
        subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def count_for_pane(items: list[WaitingItem], pane_id: str) -> int:
    return sum(1 for item in items if item.pane_id == pane_id)


def record_pane_session_if_changed(
    pane_id: str | None,
    conversation_id: str | None,
    cwd: str | None = None,
) -> None:
    """Fast-path pane_sessions registration for statusline renders: writes only when mapping changes."""
    cleaned_pane = clean_text(pane_id)
    cleaned_conv = clean_text(conversation_id)
    cleaned_cwd = clean_text(cwd)
    if cleaned_pane is None or cleaned_conv is None:
        return
    path = state_file_path()
    if path.exists():
        try:
            raw: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict):
            sessions = raw.get("paneSessions")
            if isinstance(sessions, dict):
                existing = sessions.get(cleaned_pane)
                if isinstance(existing, dict) and existing.get("conversationId") == cleaned_conv:
                    if cleaned_cwd is None or existing.get("cwd") == cleaned_cwd:
                        return
    record_pane_session(cleaned_pane, cleaned_conv, cleaned_cwd)


def record_pending_tool_call(
    tool: str,
    match_key: str,
    *,
    conversation_id: str | None,
    pane_id: str | None,
    cwd: str | None,
) -> None:
    cleaned_tool = clean_text(tool)
    if cleaned_tool is None:
        return
    entry = PendingToolCall(
        tool=cleaned_tool,
        match_key=clean_text(match_key) or "",
        created_at=time.time(),
        conversation_id=clean_text(conversation_id),
        pane_id=clean_text(pane_id),
        cwd=clean_text(cwd),
    )
    with _locked_state() as (path, state):
        state.pending_tool_calls.append(entry)
        _save_unlocked(path, state)


def pop_pending_tool_call(tool: str, match_key: str) -> PendingToolCall | None:
    cleaned_tool = clean_text(tool)
    if cleaned_tool is None:
        return None
    cleaned_key = clean_text(match_key) or ""
    matched: PendingToolCall | None = None
    with _locked_state() as (path, state):
        remaining: list[PendingToolCall] = []
        for entry in state.pending_tool_calls:
            if matched is None and entry.tool == cleaned_tool and entry.match_key == cleaned_key:
                matched = entry
            else:
                remaining.append(entry)
        if matched is not None:
            state.pending_tool_calls = remaining
            _save_unlocked(path, state)
    return matched


_SHARED_STORE_AGENT_KINDS = frozenset({"agy", "codex", "muse", "pax"})


def record_pane_session(
    pane_id: str | None,
    conversation_id: str | None,
    cwd: str | None,
) -> int:
    """Record active session for pane_id and return current open count for this session/pane."""
    old_panes_to_sync: dict[str, int] = {}
    with _locked_state() as (path, state):
        if pane_id is not None:
            entry = dict(state.pane_sessions.get(pane_id, {}))
            if conversation_id is not None:
                entry["conversationId"] = conversation_id
            if cwd is not None:
                entry["cwd"] = cwd
            if entry:
                state.pane_sessions[pane_id] = entry
        if pane_id is not None and conversation_id is not None:
            migrated_from: set[str] = set()
            updated_items: list[WaitingItem] = []
            for item in state.items:
                if item.conversation_id == conversation_id and item.pane_id != pane_id:
                    if item.pane_id is not None:
                        migrated_from.add(item.pane_id)
                    updated_items.append(replace(item, pane_id=pane_id))
                else:
                    updated_items.append(item)
            state.items = updated_items
            state.pending_answers = [
                replace(ans, pane_id=pane_id)
                if ans.conversation_id == conversation_id and ans.pane_id != pane_id
                else ans
                for ans in state.pending_answers
            ]
            state.pending_notices = [
                replace(notice, pane_id=pane_id)
                if notice.conversation_id == conversation_id and notice.pane_id != pane_id
                else notice
                for notice in state.pending_notices
            ]
            for old_pane in migrated_from:
                old_panes_to_sync[old_pane] = count_for_pane(state.items, old_pane)
        _stop_orphaned_watches(state, time.time())
        _save_unlocked(path, state)
        open_count = count_for_pane(state.items, pane_id) if pane_id is not None else 0
    for old_pane, old_count in old_panes_to_sync.items():
        sync_herdr_pane(old_pane, old_count)
    sync_herdr_pane(pane_id, open_count)
    return open_count


def add_item(
    title: str,
    detail: str | None = None,
    unblocks: str | None = None,
    options: tuple[str, ...] | None = None,
    text_answer: bool = False,
    markdown: bool = False,
    pane_id: str | None = None,
    conversation_id: str | None = None,
    cwd: str | None = None,
    watch: str | None = None,
    dismiss_on: tuple[int, ...] | None = None,
    watch_owner: str | None = None,
    route: Route | None = None,
    *,
    use_environment: bool = True,
) -> WaitingItem:
    """Add an item. With `watch`, the `WatchPoller` named by `watch_owner` polls that background task. With
    `route`, `answer_item` sends a pressed option with no note through woy-relay."""
    cleaned_title = clean_text(title)
    if cleaned_title is None:
        raise ValueError("title is required")

    resolved_pane = clean_text(pane_id)
    resolved_conv = clean_text(conversation_id)
    if use_environment:
        resolved_pane = resolved_pane or clean_text(os.environ.get("HERDR_PANE_ID"))
        resolved_conv = resolved_conv or clean_text(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
    resolved_cwd = clean_text(cwd) or os.getcwd()
    cleaned_watch = clean_text(watch)

    now = time.time()
    with _locked_state(now) as (path, state):
        if resolved_conv is None and resolved_pane is not None:
            resolved_conv = state.pane_sessions.get(resolved_pane, {}).get("conversationId")
        existing_ids = {item.id for item in state.items}
        item_id = secrets.token_hex(3)
        while item_id in existing_ids:
            item_id = secrets.token_hex(3)
        item = WaitingItem(
            id=item_id,
            title=cleaned_title,
            detail=clean_text(detail),
            unblocks=clean_text(unblocks),
            options=options,
            text_answer=(options is None and text_answer),
            markdown=markdown,
            created_at=now,
            pane_id=resolved_pane,
            conversation_id=resolved_conv,
            cwd=resolved_cwd,
            watch=cleaned_watch,
            dismiss_on=dismiss_on if cleaned_watch is not None else None,
            watch_state=WATCH_RUNNING if cleaned_watch is not None else None,
            watch_owner=clean_text(watch_owner) if cleaned_watch is not None else None,
            route=route if options is not None else None,
        )
        state.items.append(item)
        _save_unlocked(path, state)
        open_count = count_for_pane(state.items, resolved_pane) if resolved_pane is not None else 0
    sync_herdr_pane(resolved_pane, open_count)
    return item


def resolve_item(item_id: str, *, conversation_id: str | None = None) -> WaitingItem | None:
    cleaned_id = clean_text(item_id)
    if cleaned_id is None:
        return None
    removed: WaitingItem | None = None
    open_count = 0
    with _locked_state() as (path, state):
        remaining: list[WaitingItem] = []
        for item in state.items:
            if (
                item.id == cleaned_id
                and removed is None
                and (conversation_id is None or item.conversation_id == conversation_id)
            ):
                removed = item
            else:
                remaining.append(item)
        if removed is not None:
            state.items = remaining
            state.drafts.pop(removed.id, None)
            _save_unlocked(path, state)
            if removed.pane_id is not None:
                open_count = count_for_pane(state.items, removed.pane_id)
    if removed is not None:
        sync_herdr_pane(removed.pane_id, open_count)
    return removed


def resolve_conversation_items(conversation_id: str) -> int:
    """Remove all open items and pending answers for a deleted conversation."""
    cleaned_conv = clean_text(conversation_id)
    if cleaned_conv is None:
        return 0
    affected_panes: dict[str, int] = {}
    removed_count = 0
    with _locked_state() as (path, state):
        kept_items: list[WaitingItem] = []
        removed_panes: set[str] = set()
        for item in state.items:
            if item.conversation_id == cleaned_conv:
                removed_count += 1
                if item.pane_id is not None:
                    removed_panes.add(item.pane_id)
            else:
                kept_items.append(item)
        kept_answers = [ans for ans in state.pending_answers if ans.conversation_id != cleaned_conv]
        kept_notices = [notice for notice in state.pending_notices if notice.conversation_id != cleaned_conv]
        removed_ids = [item.id for item in state.items if item.conversation_id == cleaned_conv]
        changed = (
            removed_count > 0
            or len(kept_answers) != len(state.pending_answers)
            or len(kept_notices) != len(state.pending_notices)
        )
        if changed:
            state.items = kept_items
            for draft_id in removed_ids:
                state.drafts.pop(draft_id, None)
            state.pending_answers = kept_answers
            state.pending_notices = kept_notices
            _save_unlocked(path, state)
            for pane in removed_panes:
                affected_panes[pane] = count_for_pane(state.items, pane)
    for pane, open_count in affected_panes.items():
        sync_herdr_pane(pane, open_count)
    return removed_count


def list_items(
    *,
    pane_id: str | None = None,
    conversation_id: str | None = None,
    all_panes: bool = False,
) -> list[WaitingItem]:
    with _locked_state() as (path, state):
        if _stop_orphaned_watches(state, time.time()):
            _save_unlocked(path, state)
        if all_panes:
            return list(state.items)
        matched: list[WaitingItem] = []
        for item in state.items:
            if conversation_id is not None and item.conversation_id == conversation_id:
                matched.append(item)
            elif pane_id is not None and item.pane_id == pane_id:
                matched.append(item)
        return matched


def load_drafts() -> dict[str, tuple[tuple[str, ...], tuple[str, ...]]]:
    """Unsent notes and attached images by item id, as the popup left them."""
    with _locked_state() as (_path, state):
        return dict(state.drafts)


def save_draft(
    item_id: str,
    note: str | Sequence[str] | None = None,
    images: tuple[str, ...] = (),
) -> None:
    """Replace an item's unsent draft; an empty one clears it."""
    cleaned_id = clean_text(item_id)
    if cleaned_id is None:
        return
    cleaned_notes = _clean_notes(note)
    cleaned_images = tuple(path for path in (clean_text(image) for image in images) if path is not None)
    with _locked_state() as (path, state):
        if not cleaned_notes and not cleaned_images:
            state.drafts.pop(cleaned_id, None)
        else:
            state.drafts[cleaned_id] = (cleaned_notes, cleaned_images)
        _save_unlocked(path, state)


def _save_long_note(note: str) -> str | None:
    """Write an over-long note to replies_dir() and return its path; None when the write fails,
    so the note stays inline in the answer instead of being lost."""
    try:
        directory = replies_dir()
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"reply-{int(time.time())}-{secrets.token_hex(3)}.txt"
        path.write_text(note + "\n", encoding="utf-8")
    except OSError:
        return None
    return str(path)


def format_answer_message(
    item: WaitingItem,
    *,
    choice: str | None = None,
    note: str | None = None,
    notes: Sequence[str] = (),
    note_alone: bool = False,
    images: tuple[str, ...] = (),
) -> str:
    cleaned_choice = clean_text(choice)
    cleaned_notes = _clean_notes(notes)
    cleaned_single = clean_text(note)
    if cleaned_single is not None:
        cleaned_notes = (cleaned_single, *cleaned_notes)
    cleaned_images = tuple(p for p in (clean_text(i) for i in images) if p is not None)

    is_multi = len(cleaned_notes) > 1
    note_body: str | None = None
    if is_multi:
        note_body = _format_bullet_notes(cleaned_notes)
    elif cleaned_notes:
        note_body = cleaned_notes[0]

    # An over-long note is saved to a file; the answer names the file instead of carrying the text.
    # Images need no such move: they already reach the agent as paths, never as inline bytes here.
    saved_note: str | None = None
    if note_body is not None and len(note_body) > NOTE_OVERFLOW_CHARS:
        saved_path = _save_long_note(note_body)
        if saved_path is not None:
            saved_note = (
                f"saved to {saved_path} ({len(note_body)} characters) because it is long; "
                "read that file for the full text"
            )
    head = f'on the "{TITLE}" pane: {item.title} [{item.id}]'
    lines: list[str] = []
    if cleaned_choice is not None:
        lines.append(f'The user picked "{cleaned_choice}" {head}')
        if note_body is not None:
            if saved_note is not None:
                lines.append(f"{'Notes' if is_multi else 'Note'}: {saved_note}.")
            elif is_multi:
                lines.append(f"Notes:\n{note_body}")
            else:
                lines.append(f"Note: {note_body}")
    elif note_alone or item.text_answer:
        if note_body is None and not cleaned_images:
            raise ValueError("a non-empty reply is required")
        lines.append(f"The user replied {head}")
        if note_body is not None:
            lines.append(f"Reply {saved_note}." if saved_note is not None else note_body)
    else:
        lines.append(f"The user marked done {head}")
        if note_body is not None:
            if saved_note is not None:
                lines.append(f"{'Notes' if is_multi else 'Note'}: {saved_note}.")
            elif is_multi:
                lines.append(f"Notes:\n{note_body}")
            else:
                lines.append(f"Note: {note_body}")
    for image_path in cleaned_images:
        lines.append(f"Image: {image_path}")
    return "\n".join(lines)


def _herdr_pane_agent(pane_id: str) -> dict[str, object] | None:
    herdr = _herdr_bin()
    if herdr is None:
        return None
    try:
        proc = subprocess.run(
            [herdr, "agent", "get", pane_id],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        parsed: object = json.loads(proc.stdout)
    except ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    result = parsed.get("result")
    if not isinstance(result, dict):
        return None
    agent = result.get("agent")
    return agent if isinstance(agent, dict) else None


def _herdr_live_agents() -> list[dict[str, object]]:
    herdr = _herdr_bin()
    if herdr is None:
        return []
    try:
        proc = subprocess.run(
            [herdr, "agent", "list"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0:
        return []
    try:
        parsed: object = json.loads(proc.stdout)
    except ValueError:
        return []
    if not isinstance(parsed, dict):
        return []
    result = parsed.get("result")
    if not isinstance(result, dict):
        return []
    agents = result.get("agents")
    if not isinstance(agents, list):
        return []
    return [agent for agent in agents if isinstance(agent, dict)]


def _agy_summaries_db_path() -> Path | None:
    override = clean_text(os.environ.get("WAITING_ON_YOU_AGY_DB"))
    if override is not None:
        return Path(override).expanduser()
    if os.environ.get("WAITING_ON_YOU_SKIP_HERDR") == "1":
        return None
    default = Path.home() / ".gemini" / "antigravity-cli" / "conversation_summaries.db"
    return default if default.is_file() else None


def agy_root_conversation_id(conversation_id: str | None) -> str | None:
    """Resolve an Antigravity subagent conversation ID to its top-level root conversation ID
    via `~/.gemini/antigravity-cli/conversation_summaries.db` (read-only). Returns `conversation_id`
    unchanged when it is already a root conversation or the DB is absent/unreadable."""
    conv = clean_text(conversation_id)
    if conv is None:
        return None
    db_path = _agy_summaries_db_path()
    if db_path is None or not db_path.is_file():
        return conv
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.2)
    except sqlite3.Error:
        return conv
    try:
        cur = conn.cursor()
        seen: set[str] = {conv}
        current = conv
        for _ in range(10):
            row = cur.execute(
                "SELECT parent_conversation_id FROM conversation_summaries WHERE conversation_id = ?",
                (current,),
            ).fetchone()
            if not row:
                break
            parent = clean_text(row[0])
            if parent is None or parent in seen:
                break
            seen.add(parent)
            current = parent
        return current
    except sqlite3.Error:
        return conv
    finally:
        conn.close()


def is_agy_subagent(conversation_id: str | None) -> bool:
    conv = clean_text(conversation_id)
    if conv is None:
        return False
    root = agy_root_conversation_id(conv)
    return root is not None and root != conv


def canonical_herdr_pane(pane_id: str | None) -> str | None:
    """Canonicalize a (possibly pre-move) herdr pane ID via `herdr pane get <pane_id>`.
    On herdr 0.9.5+, a moved pane ID resolves deterministically to its current `pane_id`;
    a destroyed pane returns `pane_not_found` (-> None). Returns `pane_id` unchanged when
    herdr is disabled or unavailable."""
    cleaned = clean_text(pane_id)
    if cleaned is None:
        return None
    herdr = _herdr_bin()
    if herdr is None:
        return cleaned
    try:
        proc = subprocess.run(
            [herdr, "pane", "get", cleaned],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return cleaned
    if proc.returncode != 0:
        return None
    try:
        parsed: object = json.loads(proc.stdout)
    except ValueError:
        return cleaned
    if not isinstance(parsed, dict):
        return cleaned
    result = parsed.get("result")
    if not isinstance(result, dict):
        return None if "error" in parsed else cleaned
    pane_obj = result.get("pane")
    if not isinstance(pane_obj, dict):
        return None
    return clean_text(pane_obj.get("pane_id"))


def _agent_session_value(agent: dict[str, object]) -> str | None:
    session = agent.get("agent_session")
    raw = clean_text(session.get("value")) if isinstance(session, dict) else None
    return agy_root_conversation_id(raw) if raw is not None else None


def _agent_woy_badge(agent: dict[str, object]) -> int:
    tokens = agent.get("tokens")
    if isinstance(tokens, dict):
        raw_tok = tokens.get(HERDR_TOKEN)
        if isinstance(raw_tok, str) and raw_tok.isdigit():
            return int(raw_tok)
        if isinstance(raw_tok, int) and not isinstance(raw_tok, bool):
            return raw_tok
    raw_cnt = agent.get("waiting_on_you_count")
    if isinstance(raw_cnt, int) and not isinstance(raw_cnt, bool):
        return raw_cnt
    return 0


def live_herdr_pane_ids(live_agents: list[dict[str, object]] | None = None) -> set[str]:
    agents = _herdr_live_agents() if live_agents is None else live_agents
    out: set[str] = set()
    for agent in agents:
        agent_pane = clean_text(agent.get("pane_id"))
        if agent_pane is not None:
            out.add(agent_pane)
    return out


def resolve_pane_for_conversation(
    conversation_id: str | None,
    *,
    env_pane: str | None = None,
    live_agents: list[dict[str, object]] | None = None,
) -> str | None:
    """Resolve the live herdr pane hosting `conversation_id`, guarding against both:
    - a shared `agy server` inheriting another pane's `HERDR_PANE_ID` (and poisoning herdr's
      `agent_session` on that server pane), and
    - a moved pane whose shell still carries its pre-move (now-dead) `HERDR_PANE_ID`."""
    conv = clean_text(conversation_id)
    pane = clean_text(env_pane)
    agents = _herdr_live_agents() if live_agents is None else live_agents
    live_pane_ids = live_herdr_pane_ids(agents)

    # A moved pane keeps its pre-move HERDR_PANE_ID in the shell env forever. Canonicalize it via
    # `herdr pane get` first (deterministic even while a subagent flips `agent_session`), and drop
    # it if the pane is truly gone.
    if pane is not None and live_pane_ids and pane not in live_pane_ids:
        canonical = canonical_herdr_pane(pane)
        pane = canonical if canonical is not None and canonical in live_pane_ids else None

    if conv is None:
        return pane

    with _locked_state() as (_path, state):
        sessions = dict(state.pane_sessions)

    matched_recorded = [
        pane_key
        for pane_key, entry in sessions.items()
        if clean_text(entry.get("conversationId")) == conv
    ]
    live_matched_recorded = (
        [pane_key for pane_key in matched_recorded if pane_key in live_pane_ids]
        if live_pane_ids
        else list(matched_recorded)
    )
    dead_matched_recorded = (
        [pane_key for pane_key in matched_recorded if pane_key not in live_pane_ids]
        if live_pane_ids
        else []
    )

    if pane is not None and pane in live_matched_recorded:
        return pane

    # Client-side statusline renders run in each real pane and record pane_sessions, whereas a
    # shared `agy server` runs hooks (including herdr's own agent_session hook) with the server's
    # inherited HERDR_PANE_ID. Never trust env_pane when pane_sessions says it hosts another conv.
    if pane is not None:
        recorded_conv = clean_text(sessions.get(pane, {}).get("conversationId"))
        if recorded_conv is not None and recorded_conv != conv:
            pane = None

    if live_matched_recorded:
        return live_matched_recorded[-1]

    # Pass 1: trust a live agent whose session matches `conv` when no conflicting conversation is
    # recorded on that pane.
    moved_candidate: str | None = None
    for agent in agents:
        agent_pane = clean_text(agent.get("pane_id"))
        if agent_pane is None:
            continue
        if _agent_session_value(agent) != conv:
            continue
        recorded_for_agent = clean_text(sessions.get(agent_pane, {}).get("conversationId"))
        if recorded_for_agent is None or recorded_for_agent == conv:
            return agent_pane
        # Pass 2 candidate: pane moved onto a recycled pane ID whose paneSessions still holds an
        # old conversation. Only accept when `conv` previously lived on a now-dead pane.
        if dead_matched_recorded and moved_candidate is None:
            moved_candidate = agent_pane

    if moved_candidate is not None:
        return moved_candidate

    if pane is not None:
        live_conv = live_pane_conversation(pane)
        if live_conv is not None and live_conv != conv:
            return None
        return pane

    return None


def resolve_client_pane(
    conversation_id: str | None,
    *,
    env_pane: str | None = None,
) -> str | None:
    """Resolve the herdr pane for a client-side process (such as `statusline.py`) running directly
    in the user's terminal. A live `env_pane` is authoritative even after `/clear` or `/resume`;
    only a dead `env_pane` (from a pane move) falls back to live conversation lookup."""
    pane = clean_text(env_pane)
    conv = clean_text(conversation_id)
    live_agents = _herdr_live_agents()
    live_pane_ids = live_herdr_pane_ids(live_agents)
    if pane is not None:
        if not live_pane_ids or pane in live_pane_ids:
            return pane
        canonical = canonical_herdr_pane(pane)
        if canonical is not None and canonical in live_pane_ids:
            return canonical
    return resolve_pane_for_conversation(conv, env_pane=None, live_agents=live_agents)


def reconcile_herdr_state(
    live_agents: list[dict[str, object]] | None = None,
) -> dict[str, int]:
    """Reconcile stored pane bindings and herdr `waiting_on_you` badges against live herdr panes:
    - prune dead `paneSessions` entries so pre-move pane IDs cannot shadow live conversations,
    - migrate open items, pending answers, and pending notices onto a moved conversation's live pane,
    - clear or update drifted `waiting_on_you` badges on shared-store panes."""
    agents = _herdr_live_agents() if live_agents is None else live_agents
    live_pane_ids = live_herdr_pane_ids(agents)
    if not live_pane_ids:
        return {"pruned_sessions": 0, "migrated_items": 0, "synced_panes": 0}

    agent_by_pane: dict[str, dict[str, object]] = {}
    for agent in agents:
        agent_pane = clean_text(agent.get("pane_id"))
        if agent_pane is not None:
            agent_by_pane[agent_pane] = agent

    pruned_sessions = 0
    migrated_items = 0
    with _locked_state() as (path, state):
        changed = False
        dead_convs: set[str] = set()
        moved_pane_map: dict[str, str] = {}
        live_sessions: dict[str, dict[str, str]] = {}
        for pane_key, entry in state.pane_sessions.items():
            if pane_key in live_pane_ids:
                rec_conv = clean_text(entry.get("conversationId"))
                root_conv = agy_root_conversation_id(rec_conv) if rec_conv is not None else None
                if root_conv is not None and root_conv != rec_conv:
                    fixed = dict(entry)
                    fixed["conversationId"] = root_conv
                    live_sessions[pane_key] = fixed
                    changed = True
                else:
                    live_sessions[pane_key] = entry
            else:
                pruned_sessions += 1
                changed = True
                dead_conv = clean_text(entry.get("conversationId"))
                root_dead_conv = agy_root_conversation_id(dead_conv) if dead_conv is not None else None
                if root_dead_conv is not None:
                    dead_convs.add(root_dead_conv)
                canonical = canonical_herdr_pane(pane_key)
                if canonical is not None and canonical in live_pane_ids:
                    moved_pane_map[pane_key] = canonical
                    if root_dead_conv is not None:
                        migrated_entry = dict(entry)
                        migrated_entry["conversationId"] = root_dead_conv
                        live_sessions.setdefault(canonical, migrated_entry)
        if changed:
            state.pane_sessions = live_sessions

        # Canonicalize any dead item/answer/notice pane_id via `herdr pane get` too, even if its
        # pre-move paneSessions entry was already pruned earlier.
        for dead_pane in {
            p
            for p in (
                *(item.pane_id for item in state.items),
                *(ans.pane_id for ans in state.pending_answers),
                *(notice.pane_id for notice in state.pending_notices),
            )
            if p is not None and p not in live_pane_ids and p not in moved_pane_map
        }:
            canonical = canonical_herdr_pane(dead_pane)
            if canonical is not None and canonical in live_pane_ids:
                moved_pane_map[dead_pane] = canonical

        dead_item_convs = {
            item.conversation_id
            for item in state.items
            if item.conversation_id is not None
            and (item.pane_id is None or item.pane_id not in live_pane_ids)
        }
        moved_convs = dead_convs | dead_item_convs

        conv_to_live_pane: dict[str, str] = {}
        for pane_key, entry in state.pane_sessions.items():
            rec_conv = clean_text(entry.get("conversationId"))
            if rec_conv is not None:
                conv_to_live_pane[rec_conv] = pane_key

        for pane_key, agent in agent_by_pane.items():
            live_conv = _agent_session_value(agent)
            if live_conv is None:
                continue
            existing_owner = conv_to_live_pane.get(live_conv)
            if existing_owner is not None and existing_owner != pane_key:
                # Another live pane already owns `live_conv` (shared-server poisoning).
                continue
            rec_on_pane = clean_text(state.pane_sessions.get(pane_key, {}).get("conversationId"))
            if rec_on_pane is not None and rec_on_pane != live_conv and live_conv not in moved_convs:
                continue
            conv_to_live_pane[live_conv] = pane_key
            if rec_on_pane != live_conv:
                new_entry = dict(state.pane_sessions.get(pane_key, {}))
                new_entry["conversationId"] = live_conv
                agent_cwd = clean_text(agent.get("cwd"))
                if agent_cwd is not None:
                    new_entry["cwd"] = agent_cwd
                state.pane_sessions[pane_key] = new_entry
                changed = True

        updated_items: list[WaitingItem] = []
        for item in state.items:
            target_pane = (
                moved_pane_map.get(item.pane_id)
                if item.pane_id is not None and item.pane_id in moved_pane_map
                else (conv_to_live_pane.get(item.conversation_id) if item.conversation_id else None)
            )
            if target_pane is not None and item.pane_id != target_pane:
                updated_items.append(replace(item, pane_id=target_pane))
                migrated_items += 1
                changed = True
            else:
                updated_items.append(item)
        state.items = updated_items

        updated_answers: list[PendingAnswer] = []
        for ans in state.pending_answers:
            target_pane = (
                moved_pane_map.get(ans.pane_id)
                if ans.pane_id is not None and ans.pane_id in moved_pane_map
                else (conv_to_live_pane.get(ans.conversation_id) if ans.conversation_id else None)
            )
            if target_pane is not None and ans.pane_id != target_pane:
                updated_answers.append(replace(ans, pane_id=target_pane))
                changed = True
            else:
                updated_answers.append(ans)
        state.pending_answers = updated_answers

        updated_notices: list[PendingNotice] = []
        for notice in state.pending_notices:
            target_pane = (
                moved_pane_map.get(notice.pane_id)
                if notice.pane_id is not None and notice.pane_id in moved_pane_map
                else (conv_to_live_pane.get(notice.conversation_id) if notice.conversation_id else None)
            )
            if target_pane is not None and notice.pane_id != target_pane:
                updated_notices.append(replace(notice, pane_id=target_pane))
                changed = True
            else:
                updated_notices.append(notice)
        state.pending_notices = updated_notices

        if changed:
            _save_unlocked(path, state)

        desired_counts = {pane_key: count_for_pane(state.items, pane_key) for pane_key in live_pane_ids}

    synced_panes = 0
    for pane_key, desired in desired_counts.items():
        agent = agent_by_pane.get(pane_key, {})
        kind = clean_text(agent.get("agent"))
        current_badge = _agent_woy_badge(agent)
        if desired == current_badge:
            continue
        # Never clear a non-shared-store harness's badge (e.g. Claude Code has its own store).
        if desired == 0 and kind is not None and kind not in _SHARED_STORE_AGENT_KINDS:
            continue
        sync_herdr_pane(pane_key, desired)
        synced_panes += 1

    return {
        "pruned_sessions": pruned_sessions,
        "migrated_items": migrated_items,
        "synced_panes": synced_panes,
    }


def live_pane_conversation(pane_id: str) -> str | None:
    agent = _herdr_pane_agent(pane_id)
    session = agent.get("agent_session") if agent is not None else None
    raw = clean_text(session.get("value")) if isinstance(session, dict) else None
    return agy_root_conversation_id(raw) if raw is not None else None


def _herdr_pane_conversation_id(pane_id: str) -> str | None:
    conv_id = live_pane_conversation(pane_id)
    with _locked_state() as (_path, state):
        sessions = dict(state.pane_sessions)
    recorded = clean_text(sessions.get(pane_id, {}).get("conversationId"))
    if conv_id is not None:
        if recorded is not None and recorded != conv_id:
            other_owners = [
                other_pane
                for other_pane, entry in sessions.items()
                if other_pane != pane_id and clean_text(entry.get("conversationId")) == conv_id
            ]
            if other_owners:
                live_pane_ids = live_herdr_pane_ids()
                if any(not live_pane_ids or other_pane in live_pane_ids for other_pane in other_owners):
                    return recorded
        return conv_id
    return recorded


RELAY_TIMEOUT_SECONDS = 60


_WAKE_RECEIVER_KINDS = frozenset({"claude", "codex", "opencode"})
_WAKE_SETTLED_STATUSES = frozenset({"idle", "done"})


def _herdr_pane_screen(pane_id: str) -> str | None:
    herdr = _herdr_bin()
    if herdr is None:
        return None
    try:
        proc = subprocess.run(
            [herdr, "agent", "read", pane_id, "--source", "visible"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout if proc.returncode == 0 else None


def _agy_screen_idle(pane_id: str) -> bool:
    """True when an Antigravity pane's main loop sits idle at an empty composer.

    herdr reports `working` while an Antigravity background subagent runs even though the main agent is
    idle at `>` and will not fire PreInvocation/Stop hooks until prompted, and reports `idle`/`done`
    even when the user has unsent text in the composer. Antigravity hides `? for shortcuts` below the
    bottom horizontal rule both while its main turn runs (`esc to cancel`) and while the composer holds
    a draft, so requiring `? for shortcuts` directly under the last horizontal rule (with no `esc to
    cancel` below it) distinguishes an idle empty composer from both an active turn and a user draft.
    """
    screen = _herdr_pane_screen(pane_id)
    if not screen:
        return False
    tail = [line.strip() for line in screen.splitlines() if line.strip()][-12:]
    last_rule = max((idx for idx, line in enumerate(tail) if line.startswith("─" * 10)), default=-1)
    if last_rule < 0 or last_rule + 1 >= len(tail):
        return False
    footer = tail[last_rule + 1 :]
    if any(line.startswith("esc to cancel") for line in footer):
        return False
    return footer[0].startswith("? for shortcuts")


def idle_wake_kind(pane_id: str | None) -> str | None:
    """The kind of the pane's agent when it is idle and can be handed a prompt, else None.

    Pax is absent on purpose: its plugin already wakes it natively (`host.send_input` when idle), and a
    typed prompt would lose its native image delivery. In herdr, `done` is an unfocused pane whose turn
    finished (still live at its prompt), so both `idle` and `done` are wakeable. Antigravity has no
    non-terminal receiver and wakes by typing into its composer, so every wakeable Antigravity status
    (`idle`, `done`, or `working` with only background subagents running) requires the visible footer to
    show an idle empty composer (`_agy_screen_idle`); a user draft keeps the answer queued.
    """
    if pane_id is None:
        return None
    agent = _herdr_pane_agent(pane_id)
    if agent is None:
        return None
    kind = clean_text(agent.get("agent"))
    if kind not in _WAKE_RECEIVER_KINDS and kind not in ("agy", "muse"):
        return None
    status = clean_text(agent.get("agent_status"))
    if kind == "agy":
        if status in _WAKE_SETTLED_STATUSES or status == "working":
            return kind if _agy_screen_idle(pane_id) else None
        return None
    if status in _WAKE_SETTLED_STATUSES:
        return kind
    return None


def _run_wake(argv: list[str]) -> tuple[int | None, str]:
    """Run herdr-send in its own process group; (exit code, stderr), code None when it never finished.

    Mirrors _relay: a timeout or interruption stops herdr-send and everything it started.
    """
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return None, f"herdr-send did not start: {exc}"
    try:
        _, err = proc.communicate(timeout=RELAY_TIMEOUT_SECONDS)
    except BaseException as exc:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                proc.poll()
                os.killpg(proc.pid, 0)
                time.sleep(0.05)
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        if isinstance(exc, subprocess.TimeoutExpired):
            return None, f"herdr-send timed out after {RELAY_TIMEOUT_SECONDS} s, delivery unconfirmed"
        raise
    return proc.returncode, err.decode(errors="replace")


def _wake_idle_agent(item: WaitingItem, message: str, kind: str) -> str | None:
    """Hand an answer to its idle agent via herdr-send. None once the agent has it (its turn started, or
    its harness queued the prompt); otherwise why the answer queued instead.

    Antigravity has no receiver, so its sends type (`--type`), which herdr-send only does after its
    dialog, focus, and empty-box checks pass. Muse types the same guarded way on its own. A receiver
    kind that answers exit 4 (no session id) retries typed. A send that times out may still have landed;
    the queued copy then names it unconfirmed, as a failed relay does.
    """
    sender = shutil.which("herdr-send")
    if sender is None:
        return "herdr-send is not on PATH"
    assert item.pane_id is not None
    attempts: list[list[str]] = [["--type"]] if kind == "agy" else [[]]
    if kind in _WAKE_RECEIVER_KINDS:
        attempts.append(["--type"])
    why = "herdr-send was not run"
    for extra in attempts:
        code, err = _run_wake([sender, item.pane_id, message, *extra])
        if code == 0 or (code == 3 and "queued the message" in err):
            return None
        if code is None:
            why = err
        else:
            lines = [line.strip() for line in err.splitlines() if line.strip()]
            why = f"herdr-send exited {code}, delivery unconfirmed: {lines[-1] if lines else 'no output'}"
        if code != 4:
            break
    return why


def _relay(item: WaitingItem, route: Route, choice: str) -> str | None:
    """Send a pressed option to the agent the route names, through a `woy-relay` command on PATH that confirms
    delivery. The payload goes hex-encoded as one argument, with no shell. None once woy-relay exited 0; otherwise
    why the answer goes to the item's own agent instead.

    woy-relay runs in its own process group, so a timeout or an interruption stops the herdr-send under it too.
    """
    relay = shutil.which("woy-relay")
    if relay is None:
        return "woy-relay is not on PATH"
    payload = {
        "agent": route.agent,
        "ref": route.ref,
        "choice": choice,
        "title": item.title,
        "followup": dict(route.followups).get(choice),
        "pane": item.pane_id,
    }
    try:
        proc = subprocess.Popen(
            [relay, json.dumps(payload).encode().hex()],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
    except OSError as exc:
        return f"woy-relay did not start: {exc}"
    try:
        _, err = proc.communicate(timeout=RELAY_TIMEOUT_SECONDS)
    except BaseException as exc:
        # SIGTERM first, so herdr-send's EXIT trap removes its temp file; SIGKILL whatever of the group is left.
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                proc.poll()
                os.killpg(proc.pid, 0)
                time.sleep(0.05)
            os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
        if isinstance(exc, subprocess.TimeoutExpired):
            return f"woy-relay timed out after {RELAY_TIMEOUT_SECONDS} s, delivery unconfirmed"
        raise
    if proc.returncode == 0:
        return None
    lines = [line.strip() for line in err.decode(errors="replace").splitlines() if line.strip()]
    return f"woy-relay exited {proc.returncode}, delivery unconfirmed: {lines[-1] if lines else 'no output'}"


def _pending_answer(item: WaitingItem, text: str, now: float, images: tuple[str, ...]) -> PendingAnswer:
    return PendingAnswer(
        id=item.id,
        text=text,
        created_at=now,
        pane_id=item.pane_id,
        conversation_id=item.conversation_id,
        cwd=item.cwd,
        images=images,
    )


def answer_item(
    item_id: str,
    *,
    choice: str | None = None,
    note: str | None = None,
    notes: Sequence[str] = (),
    note_alone: bool = False,
    images: tuple[str, ...] = (),
) -> tuple[WaitingItem, str, str]:
    """Answer an item: hand it to the agent now when it is idle, else queue it for the harness hook.

    An idle agent that can be handed a prompt gets the answer through herdr-send (`sent`): Antigravity
    and its kin fire no hook while idle, so a queued answer would sleep until the user's next prompt. A
    busy agent keeps the queue, which its Stop/PreInvocation hook drains into the running turn. A pressed
    option with no note or image on an item with a route goes through woy-relay instead; the item's own
    agent then reads a notice on its next turn. Any other answer to a routed item, or a relay or wake that
    fails, is delivered as usual with a line saying why.

    Returns (item, formatted_message, delivery_mode) where delivery_mode is 'sent' (handed to the idle
    agent), 'queued' (delivered by a harness hook or plugin watcher), or 'relayed to <agent>'.
    """
    cleaned_id = clean_text(item_id)
    if cleaned_id is None:
        raise ValueError("item id is required")
    cleaned_images = tuple(p for p in (clean_text(i) for i in images) if p is not None)
    cleaned_choice = clean_text(choice)

    now = time.time()
    target: WaitingItem | None = None
    open_count = 0
    message = ""
    why: str | None = None
    with _locked_state(now) as (path, state):
        remaining: list[WaitingItem] = []
        for item in state.items:
            if item.id == cleaned_id and target is None:
                target = item
            else:
                remaining.append(item)
        if target is None:
            raise KeyError(f"no item {cleaned_id} on the pane")
        message = format_answer_message(
            target,
            choice=choice,
            note=note,
            notes=notes,
            note_alone=note_alone,
            images=cleaned_images,
        )
        state.items = remaining
        state.drafts.pop(target.id, None)
        has_notes = clean_text(note) is not None or bool(_clean_notes(notes))
        if target.route is not None:
            if cleaned_choice is None:
                why = "the user answered without picking an option"
            elif has_notes or cleaned_images:
                why = "the user added a note or an image"
        if target.route is not None and why is not None:
            message = f"{message}\nRouted to {target.route.agent}, not relayed: {why}."
            state.pending_answers.append(_pending_answer(target, message, now, cleaned_images))
        # A routed relay and an idle wake both decide after this block; either appends the pending
        # answer itself when it does not deliver, so an unrouted answer waits for the wake outcome.
        _save_unlocked(path, state)
        if target.pane_id is not None:
            open_count = count_for_pane(state.items, target.pane_id)

    wake_kind = idle_wake_kind(target.pane_id) if target.route is None else None
    if target.route is not None and cleaned_choice is not None and why is None:
        # The item is already off the list: whatever stops the relay, the answer goes to the item's agent.
        interrupted: BaseException | None = None
        try:
            sync_herdr_pane(target.pane_id, open_count)
            why = _relay(target, target.route, cleaned_choice)
        except Exception as exc:
            why = f"the relay failed ({type(exc).__name__}), delivery unconfirmed"
        except BaseException as exc:
            interrupted = exc
            why = f"the relay was interrupted ({type(exc).__name__}), delivery unconfirmed"
        with _locked_state() as (path, state):
            if why is None:
                _queue_notice(
                    state,
                    target,
                    f'The user picked "{cleaned_choice}" on the {_item_head(target)}; '
                    f"woy-relay delivered it to {target.route.agent}",
                    time.time(),
                )
            else:
                message = f"{message}\nRouted to {target.route.agent}, not relayed: {why}."
                state.pending_answers.append(_pending_answer(target, message, time.time(), cleaned_images))
            _save_unlocked(path, state)
        if why is None:
            return target, message, f"relayed to {target.route.agent}"
        if interrupted is not None:
            raise interrupted
    elif wake_kind is not None:
        # Idle agent: hand it the answer now, or queue it with why it could not be handed over.
        interrupted = None
        try:
            sync_herdr_pane(target.pane_id, open_count)
            wake_why = _wake_idle_agent(target, message, wake_kind)
        except Exception as exc:
            wake_why = f"the wake failed ({type(exc).__name__}), delivery unconfirmed"
        except BaseException as exc:
            interrupted = exc
            wake_why = f"the wake was interrupted ({type(exc).__name__}), delivery unconfirmed"
        if wake_why is None:
            return target, message, "sent"
        message = f"{message}\nNot sent straight to the idle agent: {wake_why}."
        with _locked_state() as (path, state):
            state.pending_answers.append(_pending_answer(target, message, time.time(), cleaned_images))
            _save_unlocked(path, state)
        if interrupted is not None:
            raise interrupted
    else:
        sync_herdr_pane(target.pane_id, open_count)
        if target.route is None:
            with _locked_state() as (path, state):
                state.pending_answers.append(_pending_answer(target, message, time.time(), cleaned_images))
                _save_unlocked(path, state)

    return target, message, "queued"


def drain_pending_answers(
    *,
    conversation_id: str | None = None,
    pane_id: str | None = None,
) -> list[PendingAnswer]:
    """Pop all pending answers matching conversation_id or pane_id."""
    if conversation_id is None and pane_id is None:
        return []
    drained: list[PendingAnswer] = []
    with _locked_state() as (path, state):
        kept: list[PendingAnswer] = []
        for ans in state.pending_answers:
            matches = (
                (conversation_id is not None and ans.conversation_id == conversation_id)
                or (
                    ans.conversation_id is None
                    and pane_id is not None
                    and ans.pane_id == pane_id
                )
            )
            if matches:
                drained.append(ans)
            else:
                kept.append(ans)
        if drained:
            state.pending_answers = kept
            _save_unlocked(path, state)
    return drained


def _item_head(item: WaitingItem) -> str:
    return f'"{TITLE}" pane: {item.title} [{item.id}]'


def _queue_notice(state: StoreState, item: WaitingItem, text: str, now: float) -> None:
    state.pending_notices.append(
        PendingNotice(
            id=item.id,
            text=text,
            created_at=now,
            pane_id=item.pane_id,
            conversation_id=item.conversation_id,
        )
    )


def dismiss_item(item_id: str) -> WaitingItem | None:
    """Remove an item the user dismissed without answering, and tell the agent on its next turn."""
    cleaned_id = clean_text(item_id)
    if cleaned_id is None:
        return None
    now = time.time()
    removed: WaitingItem | None = None
    open_count = 0
    with _locked_state(now) as (path, state):
        removed = next((item for item in state.items if item.id == cleaned_id), None)
        if removed is None:
            return None
        state.items = [item for item in state.items if item is not removed]
        state.drafts.pop(removed.id, None)
        _queue_notice(state, removed, f"The user dismissed without answering on the {_item_head(removed)}", now)
        _save_unlocked(path, state)
        if removed.pane_id is not None:
            open_count = count_for_pane(state.items, removed.pane_id)
    sync_herdr_pane(removed.pane_id, open_count)
    return removed


def _watch_stopped_text(item: WaitingItem) -> str:
    return f"Watch stopped before it exited; the item stays on the {_item_head(item)}"


def finish_watch(item_id: str, owner_id: str, exit_code: int | None) -> WaitingItem | None:
    """Apply the end of an item's watched task, and tell the agent on its next turn. Returns the item as it ends up.

    `exit_code` is None when the task was stopped or killed: the item stays, marked stopped. An exit code in
    `dismiss_on`, or any exit code when the item lists none, removes the item; any other leaves it open.
    Does nothing when the item is gone or the watch already ended.
    """
    now = time.time()
    removed = False
    with _locked_state(now) as (path, state):
        index = next(
            (
                i
                for i, item in enumerate(state.items)
                if item.id == item_id and item.watch_state == WATCH_RUNNING and item.watch_owner == owner_id
            ),
            None,
        )
        if index is None:
            return None
        item = state.items[index]
        codes = item.dismiss_on
        if exit_code is not None and (exit_code < 0 or exit_code in _KILLED_EXIT_CODES) and (
            codes is None or exit_code not in codes
        ):
            exit_code = None
        if exit_code is None:
            ended = replace(item, watch_state=WATCH_STOPPED)
            state.items[index] = ended
            text = _watch_stopped_text(item)
        elif codes is None or exit_code in codes:
            ended = replace(item, watch_state=WATCH_EXITED, watch_exit_code=exit_code)
            del state.items[index]
            state.drafts.pop(item.id, None)
            removed = True
            text = f"Watch exited with code {exit_code}; the item left the {_item_head(item)}"
        else:
            ended = replace(item, watch_state=WATCH_EXITED, watch_exit_code=exit_code)
            state.items[index] = ended
            text = f"Watch exited with code {exit_code}; the item stays on the {_item_head(item)}"
        _queue_notice(state, item, text, now)
        _save_unlocked(path, state)
        open_count = count_for_pane(state.items, item.pane_id) if item.pane_id is not None else 0
    if removed:
        sync_herdr_pane(item.pane_id, open_count)
    return ended


def drain_notices(
    *,
    conversation_id: str | None = None,
    pane_id: str | None = None,
) -> list[PendingNotice]:
    """Pop the notices for conversation_id, or for pane_id when a notice has no conversation."""
    if conversation_id is None and pane_id is None:
        return []
    with _locked_state() as (path, state):
        changed = _stop_orphaned_watches(state, time.time())
        drained: list[PendingNotice] = []
        kept: list[PendingNotice] = []
        for notice in state.pending_notices:
            matches = (conversation_id is not None and notice.conversation_id == conversation_id) or (
                notice.conversation_id is None and pane_id is not None and notice.pane_id == pane_id
            )
            (drained if matches else kept).append(notice)
        if drained:
            state.pending_notices = kept
            changed = True
        if changed:
            _save_unlocked(path, state)
    return drained


def watch_status_line(item: WaitingItem) -> str | None:
    """The line the pane shows under a watched item."""
    if item.watch_state == WATCH_RUNNING:
        codes = item.dismiss_on
        when = "ends" if codes is None else "exits " + " or ".join(str(code) for code in codes)
        return f"clears itself when its watch {when}"
    if item.watch_state == WATCH_EXITED:
        return f"watch exited {item.watch_exit_code}"
    if item.watch_state == WATCH_STOPPED:
        return "watch stopped"
    return None


def _owner_locks_dir() -> Path:
    return state_file_path().parent / "watch-owners"


def _owner_lock_path(owner_id: str) -> Path:
    return _owner_locks_dir() / f"{owner_id}.lock"


def _owner_alive(owner_id: str | None) -> bool:
    """Whether the WatchPoller `owner_id` still runs: it holds its lock file until it closes or its process dies."""
    if owner_id is None:
        return False
    path = _owner_lock_path(owner_id)
    try:
        lock_file = path.open("r", encoding="utf-8")
    except OSError:
        return False
    with lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        path.unlink(missing_ok=True)
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
    return False


def _stop_orphaned_watches(state: StoreState, now: float) -> bool:
    """Mark stopped every running watch whose WatchPoller is gone. Returns whether anything changed."""
    alive: dict[str | None, bool] = {}
    changed = False
    for index, item in enumerate(state.items):
        if item.watch_state != WATCH_RUNNING:
            continue
        if item.watch_owner not in alive:
            alive[item.watch_owner] = _owner_alive(item.watch_owner)
        if alive[item.watch_owner]:
            continue
        state.items[index] = replace(item, watch_state=WATCH_STOPPED)
        _queue_notice(state, item, _watch_stopped_text(item), now)
        changed = True
    return changed


def running_watches(*, owner_id: str | None = None, conversation_id: str | None = None) -> list[WaitingItem]:
    """The items whose watch still runs, of one WatchPoller or one conversation when given."""
    with _locked_state() as (_path, state):
        return [
            item
            for item in state.items
            if item.watch_state == WATCH_RUNNING
            and (owner_id is None or item.watch_owner == owner_id)
            and (conversation_id is None or item.conversation_id == conversation_id)
        ]


@dataclass(frozen=True)
class WatchEnd:
    """How a watched background task ended: its exit code, or None when it was stopped or killed."""

    exit_code: int | None


def apply_watch_ends(items: list[WaitingItem], task_end: Callable[[WaitingItem], WatchEnd | None]) -> int:
    """Apply the end of each item's task that has ended, on behalf of the WatchPoller that owns it.

    Returns how many watches ended. A task whose end cannot be read yet counts as still running.
    """
    ended = 0
    for item in items:
        try:
            end = task_end(item)
        except (OSError, ValueError):
            continue
        if end is not None and item.watch_owner is not None:
            finish_watch(item.id, item.watch_owner, end.exit_code)
            ended += 1
    return ended


def _sweep_dead_owner_locks(own: str) -> None:
    """Remove the lock files of WatchPollers whose process died, whether or not they left a watch running."""
    try:
        names = [entry.name for entry in os.scandir(_owner_locks_dir()) if entry.name.endswith(".lock")]
    except FileNotFoundError:
        return
    for name in names:
        owner_id = name.removesuffix(".lock")
        if owner_id != own:
            _owner_alive(owner_id)


class WatchPoller:
    """Polls the harness's own background tasks that this session's items watch, and applies each end to its item.

    waiting-on-you never starts a task: the agent starts it with its own tools, so the harness's approvals and
    hooks apply. `task_end` reads how a task ended from what the harness leaves on disk, and returns None while
    it runs. The poller holds a lock file while it lives, so `list_items` can tell when its process died and
    mark its watches stopped. Starting and closing a poller also removes the lock files of pollers that died.
    Its thread runs only while it has a running watch: call `start` after each add.
    """

    def __init__(self, task_end: Callable[[WaitingItem], WatchEnd | None]) -> None:
        self.owner_id = secrets.token_hex(8)
        self._lock_path = _owner_lock_path(self.owner_id)
        # Under the state lock, so a sweep never sees this lock file between its creation and its flock.
        with _locked_state():
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            self._lock_file = self._lock_path.open("a+", encoding="utf-8")
            fcntl.flock(self._lock_file.fileno(), fcntl.LOCK_EX)
            _sweep_dead_owner_locks(self.owner_id)
        self._task_end = task_end
        self._polling = threading.Lock()
        self._guard = threading.Lock()
        self._thread: threading.Thread | None = None
        self._wanted = False
        self._closed = threading.Event()

    def start(self) -> None:
        """Poll until no watch of this poller runs; call it after adding a watch."""
        with self._guard:
            self._wanted = True
            if self._thread is None and not self._closed.is_set():
                self._thread = threading.Thread(target=self._run, name="woy-watch-poller", daemon=True)
                self._thread.start()

    def _run(self) -> None:
        while not self._closed.wait(WATCH_POLL_SECONDS):
            with self._guard:
                self._wanted = False
            try:
                running = self.poll()
            except Exception:
                _LOGGER.warning("waiting-on-you: polling watched tasks failed; retrying", exc_info=True)
                running = True
            with self._guard:
                # A `start` during the poll sets `_wanted`, so a watch added meanwhile is never left unpolled.
                if not running and not self._wanted:
                    self._thread = None
                    return

    def poll(self) -> bool:
        """Apply the end of every watched task that has ended. Returns whether a watch still runs."""
        with self._polling:
            running = running_watches(owner_id=self.owner_id)
            return apply_watch_ends(running, self._task_end) < len(running)

    def close(self, timeout: float = 5.0) -> None:
        """Stop polling: each watch whose task has not ended reads as stopped, since its session is ending."""
        self._closed.set()
        with self._guard:
            thread = self._thread
        if thread is not None:
            thread.join(timeout)
        try:
            self.poll()
            for item in running_watches(owner_id=self.owner_id):
                finish_watch(item.id, self.owner_id, None)
        except OSError:
            _LOGGER.warning("waiting-on-you: could not mark this session's watches stopped", exc_info=True)
        with _locked_state():
            _sweep_dead_owner_locks(self.owner_id)
            self._lock_path.unlink(missing_ok=True)
            self._lock_file.close()


def current_herdr_pane() -> tuple[str | None, str | None]:
    """Return (pane_id, conversation_id) for the originating or focused herdr pane."""
    # Herdr sets HERDR_ACTIVE_PANE_ID to the pane that was focused before spawning a
    # keys.command binding (e.g. type = "pane" or type = "popup"). Prefer it over
    # `herdr pane current`, which points at the temporary overlay pane itself.
    active_pane = clean_text(os.environ.get("HERDR_ACTIVE_PANE_ID"))
    if active_pane is not None:
        return active_pane, _herdr_pane_conversation_id(active_pane)

    herdr = _herdr_bin()
    if herdr is None:
        return clean_text(os.environ.get("HERDR_PANE_ID")), clean_text(
            os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        )
    try:
        proc = subprocess.run(
            [herdr, "pane", "current"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None, None
    if proc.returncode != 0:
        return None, None
    try:
        parsed: object = json.loads(proc.stdout)
    except ValueError:
        return None, None
    if not isinstance(parsed, dict):
        return None, None
    result = parsed.get("result")
    if not isinstance(result, dict):
        return None, None
    pane = result.get("pane")
    if not isinstance(pane, dict):
        return None, None
    pane_id = clean_text(pane.get("pane_id"))
    conv_id: str | None = None
    session = pane.get("agent_session")
    if isinstance(session, dict):
        conv_id = clean_text(session.get("value"))
    return pane_id, conv_id
