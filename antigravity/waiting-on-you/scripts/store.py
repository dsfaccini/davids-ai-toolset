#!/usr/bin/env python3
"""Persistent state store, herdr metadata sync, and answer delivery for waiting-on-you."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import secrets
import shutil
import subprocess
import time
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

SAVED_FOR_SECONDS = 30 * 24 * 60 * 60
TITLE = "Waiting on you"
HERDR_SOURCE = "waiting-on-you"
HERDR_TOKEN = "waiting_on_you"


@dataclass(frozen=True)
class WaitingItem:
    id: str
    title: str
    detail: str | None = None
    unblocks: str | None = None
    options: tuple[str, ...] | None = None
    text_answer: bool = False
    created_at: float = 0.0
    pane_id: str | None = None
    conversation_id: str | None = None
    cwd: str | None = None
    delivery: str | None = None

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
        if self.pane_id is not None:
            data["paneId"] = self.pane_id
        if self.conversation_id is not None:
            data["conversationId"] = self.conversation_id
        if self.cwd is not None:
            data["cwd"] = self.cwd
        if self.delivery is not None:
            data["delivery"] = self.delivery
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
        return cls(
            id=item_id,
            title=title,
            detail=clean_text(raw.get("detail")),
            unblocks=clean_text(raw.get("unblocks")),
            options=options,
            text_answer=(options is None and raw.get("textAnswer") is True),
            created_at=created_at,
            pane_id=clean_text(raw.get("paneId")),
            conversation_id=clean_text(raw.get("conversationId")),
            cwd=clean_text(raw.get("cwd")),
            delivery=clean_text(raw.get("delivery")),
        )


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


@dataclass
class StoreState:
    items: list[WaitingItem]
    pending_answers: list[PendingAnswer]
    pane_sessions: dict[str, dict[str, str]]


def clean_text(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    stripped = value.strip()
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


def state_file_path() -> Path:
    override = clean_text(os.environ.get("WAITING_ON_YOU_STATE_FILE"))
    if override is not None:
        return Path(override).expanduser()
    xdg_state = clean_text(os.environ.get("XDG_STATE_HOME"))
    base = Path(xdg_state).expanduser() if xdg_state is not None else Path.home() / ".local" / "state"
    return base / "waiting-on-you" / "antigravity.json"


def images_dir() -> Path:
    return state_file_path().parent / "images"


def _empty_state() -> StoreState:
    return StoreState(items=[], pending_answers=[], pane_sessions={})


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

    return StoreState(items=items, pending_answers=pending, pane_sessions=pane_sessions)


def _save_unlocked(path: Path, state: StoreState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "version": 1,
        "items": [item.to_dict() for item in state.items],
        "pendingAnswers": [ans.to_dict() for ans in state.pending_answers],
        "paneSessions": state.pane_sessions,
    }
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


def record_pane_session(
    pane_id: str | None,
    conversation_id: str | None,
    cwd: str | None,
) -> int:
    """Record active session for pane_id and return current open count for this session/pane."""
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
            updated_items: list[WaitingItem] = []
            for item in state.items:
                if item.conversation_id == conversation_id and item.pane_id != pane_id:
                    updated_items.append(
                        WaitingItem(
                            id=item.id,
                            title=item.title,
                            detail=item.detail,
                            unblocks=item.unblocks,
                            options=item.options,
                            text_answer=item.text_answer,
                            created_at=item.created_at,
                            pane_id=pane_id,
                            conversation_id=item.conversation_id,
                            cwd=item.cwd,
                            delivery=item.delivery,
                        )
                    )
                else:
                    updated_items.append(item)
            state.items = updated_items
        _save_unlocked(path, state)
        open_count = count_for_pane(state.items, pane_id) if pane_id is not None else 0
    sync_herdr_pane(pane_id, open_count)
    return open_count


def add_item(
    title: str,
    detail: str | None = None,
    unblocks: str | None = None,
    options: tuple[str, ...] | None = None,
    text_answer: bool = False,
    pane_id: str | None = None,
    conversation_id: str | None = None,
    cwd: str | None = None,
    delivery: str | None = None,
) -> WaitingItem:
    cleaned_title = clean_text(title)
    if cleaned_title is None:
        raise ValueError("title is required")

    resolved_pane = clean_text(pane_id) or clean_text(os.environ.get("HERDR_PANE_ID"))
    resolved_conv = clean_text(conversation_id) or clean_text(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
    resolved_cwd = clean_text(cwd) or os.getcwd()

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
            created_at=now,
            pane_id=resolved_pane,
            conversation_id=resolved_conv,
            cwd=resolved_cwd,
            delivery=clean_text(delivery),
        )
        state.items.append(item)
        _save_unlocked(path, state)
        open_count = count_for_pane(state.items, resolved_pane) if resolved_pane is not None else 0
    sync_herdr_pane(resolved_pane, open_count)
    return item


def resolve_item(item_id: str) -> WaitingItem | None:
    cleaned_id = clean_text(item_id)
    if cleaned_id is None:
        return None
    removed: WaitingItem | None = None
    open_count = 0
    with _locked_state() as (path, state):
        remaining: list[WaitingItem] = []
        for item in state.items:
            if item.id == cleaned_id and removed is None:
                removed = item
            else:
                remaining.append(item)
        if removed is not None:
            state.items = remaining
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
        changed = removed_count > 0 or len(kept_answers) != len(state.pending_answers)
        if changed:
            state.items = kept_items
            state.pending_answers = kept_answers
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
    with _locked_state() as (_path, state):
        if all_panes:
            return list(state.items)
        matched: list[WaitingItem] = []
        for item in state.items:
            if conversation_id is not None and item.conversation_id == conversation_id:
                matched.append(item)
            elif pane_id is not None and item.pane_id == pane_id:
                matched.append(item)
        return matched


def format_answer_message(
    item: WaitingItem,
    *,
    choice: str | None = None,
    note: str | None = None,
    note_alone: bool = False,
    images: tuple[str, ...] = (),
) -> str:
    cleaned_choice = clean_text(choice)
    cleaned_note = clean_text(note)
    cleaned_images = tuple(p for p in (clean_text(i) for i in images) if p is not None)
    head = f'on the "{TITLE}" pane: {item.title} [{item.id}]'
    lines: list[str] = []
    if cleaned_choice is not None:
        lines.append(f'The user picked "{cleaned_choice}" {head}')
        if cleaned_note is not None:
            lines.append(f"Note: {cleaned_note}")
    elif note_alone or item.text_answer:
        if cleaned_note is None and not cleaned_images:
            raise ValueError("a non-empty reply is required")
        lines.append(f"The user replied {head}")
        if cleaned_note is not None:
            lines.append(cleaned_note)
    else:
        lines.append(f"The user marked done {head}")
        if cleaned_note is not None:
            lines.append(f"Note: {cleaned_note}")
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


def _herdr_pane_status(pane_id: str) -> str | None:
    agent = _herdr_pane_agent(pane_id)
    return clean_text(agent.get("agent_status")) if agent is not None else None


def _herdr_pane_conversation_id(pane_id: str) -> str | None:
    agent = _herdr_pane_agent(pane_id)
    if agent is not None:
        session = agent.get("agent_session")
        if isinstance(session, dict):
            conv_id = clean_text(session.get("value"))
            if conv_id is not None:
                return conv_id
    with _locked_state() as (_path, state):
        return clean_text(state.pane_sessions.get(pane_id, {}).get("conversationId"))


def _send_herdr_prompt(pane_id: str, text: str) -> bool:
    herdr = _herdr_bin()
    if herdr is None:
        return False
    try:
        proc = subprocess.run(
            [herdr, "agent", "prompt", pane_id, text],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def answer_item(
    item_id: str,
    *,
    choice: str | None = None,
    note: str | None = None,
    note_alone: bool = False,
    images: tuple[str, ...] = (),
) -> tuple[WaitingItem, str, str]:
    """Answer an item and deliver it immediately if idle, or queue for Stop/PreInvocation hook.

    Returns (item, formatted_message, delivery_mode) where delivery_mode is
    'prompt' (sent via herdr agent prompt) or 'queued' (will be injected by hook or plugin watcher).
    """
    cleaned_id = clean_text(item_id)
    if cleaned_id is None:
        raise ValueError("item id is required")
    cleaned_images = tuple(p for p in (clean_text(i) for i in images) if p is not None)

    now = time.time()
    target: WaitingItem | None = None
    open_count = 0
    message = ""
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
            note_alone=note_alone,
            images=cleaned_images,
        )
        state.items = remaining
        state.pending_answers.append(
            PendingAnswer(
                id=target.id,
                text=message,
                created_at=now,
                pane_id=target.pane_id,
                conversation_id=target.conversation_id,
                cwd=target.cwd,
                images=cleaned_images,
            )
        )
        _save_unlocked(path, state)
        if target.pane_id is not None:
            open_count = count_for_pane(state.items, target.pane_id)

    sync_herdr_pane(target.pane_id, open_count)

    # If the target pane uses herdr prompt delivery and is idle/done, deliver right away and unqueue.
    if target.delivery != "queue" and target.pane_id is not None:
        status = _herdr_pane_status(target.pane_id)
        if status in ("idle", "done") and _send_herdr_prompt(target.pane_id, message):
            with _locked_state() as (path, state):
                state.pending_answers = [
                    ans for ans in state.pending_answers if not (ans.id == target.id and ans.text == message)
                ]
                _save_unlocked(path, state)
            return target, message, "prompt"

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
