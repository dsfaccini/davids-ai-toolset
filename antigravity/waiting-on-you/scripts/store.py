#!/usr/bin/env python3
"""Persistent state store, herdr metadata sync, answer delivery, and watched background tasks for waiting-on-you."""

from __future__ import annotations

import contextlib
import contextvars
import errno
import fcntl
import json
import logging
import os
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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
ROUTE_MULTI_SELECT_ERROR = "route does not support multiSelect"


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
    multi_select: bool = False
    text_answer: bool = False
    markdown: bool = False
    created_at: float = 0.0
    pane_id: str | None = None
    herdr_session: str | None = None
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
        if self.multi_select:
            data["multiSelect"] = True
        if self.text_answer:
            data["textAnswer"] = True
        if self.markdown:
            data["markdown"] = True
        if self.pane_id is not None:
            data["paneId"] = self.pane_id
        if self.herdr_session is not None:
            data["herdrSession"] = self.herdr_session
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
        multi_select = options is not None and raw.get("multiSelect") is True
        created_raw = raw.get("createdAt")
        created_at = float(created_raw) if isinstance(created_raw, (int, float)) else 0.0
        watch = clean_text(raw.get("watch"))
        return cls(
            id=item_id,
            title=title,
            detail=clean_text(raw.get("detail")),
            unblocks=clean_text(raw.get("unblocks")),
            options=options,
            multi_select=multi_select,
            text_answer=(options is None and raw.get("textAnswer") is True),
            markdown=(raw.get("markdown") is True),
            created_at=created_at,
            pane_id=clean_text(raw.get("paneId")),
            herdr_session=clean_text(raw.get("herdrSession")),
            conversation_id=clean_text(raw.get("conversationId")),
            cwd=clean_text(raw.get("cwd")),
            watch=watch,
            dismiss_on=clean_exit_codes(raw.get("dismissOn")) if watch is not None else None,
            watch_state=clean_text(raw.get("watchState")) if watch is not None else None,
            watch_exit_code=clean_exit_code(raw.get("watchExitCode")),
            watch_owner=clean_text(raw.get("watchOwner")),
            route=clean_route(raw.get("route"), options, multi_select=multi_select),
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
    herdr_session: str | None = None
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
        if self.herdr_session is not None:
            data["herdrSession"] = self.herdr_session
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
            herdr_session=clean_text(raw.get("herdrSession")),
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
    herdr_session: str | None = None
    conversation_id: str | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "id": self.id,
            "text": self.text,
            "createdAt": self.created_at,
        }
        if self.pane_id is not None:
            data["paneId"] = self.pane_id
        if self.herdr_session is not None:
            data["herdrSession"] = self.herdr_session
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
            herdr_session=clean_text(raw.get("herdrSession")),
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
    herdr_session: str | None = None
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
        if self.herdr_session is not None:
            data["herdrSession"] = self.herdr_session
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
            herdr_session=clean_text(raw.get("herdrSession")),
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
    draft_choices: dict[str, tuple[int, ...]]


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


def clean_route(
    value: object,
    options: tuple[str, ...] | None,
    *,
    multi_select: bool = False,
) -> Route | None:
    """A route with an agent and a ref, on a single-select item with options, keeping the followups of those options only."""
    if not isinstance(value, dict) or options is None or multi_select:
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


def claude_open_file_path() -> Path:
    """Read-only sibling snapshot written by the Claude Code waiting-on-you mod for cross-harness awareness."""
    return state_file_path().parent / "claude-open.json"


@dataclass(frozen=True)
class OpenItemEntry:
    """An open waiting-on-you item together with its external harness tag when read from a peer store."""

    item: WaitingItem
    harness: str | None = None


@dataclass(frozen=True)
class DuplicateMatch:
    """An existing open item that likely duplicates a candidate `add` call."""

    item: WaitingItem
    reasons: tuple[str, ...]
    harness: str | None = None


class DuplicateItemError(ValueError):
    """Raised by `add_item(..., check_duplicates=True)` when open items likely duplicate the request."""

    def __init__(self, matches: tuple[DuplicateMatch, ...]) -> None:
        self.matches = matches
        super().__init__("possible duplicate of existing open waiting-on-you item(s)")


_STOPWORDS = frozenset({
    "a", "about", "after", "all", "also", "an", "and", "any", "are", "as", "at",
    "be", "been", "before", "being", "but", "by", "can", "could", "do",
    "does", "for", "from", "has", "have", "he", "her", "here", "him", "his", "how",
    "i", "if", "in", "into", "is", "it", "its", "just", "me", "more", "my", "need",
    "needed", "needs", "no", "not", "now", "of", "on", "one", "only", "onto", "or",
    "our", "out", "over", "please", "ready", "she", "should", "so", "some", "still",
    "than", "that", "the", "their", "them", "then", "there", "these", "they", "this",
    "to", "under", "up", "us", "waiting", "was", "we", "were", "what", "when",
    "where", "which", "who", "will", "with", "would", "yes", "you", "your",
})

_GENERIC_COMMANDS = frozenset({
    "allowduplicate: true",
    "allow_duplicate=true",
    "bun test",
    "cargo test",
    "false",
    "git pull",
    "git push",
    "git status",
    "ls",
    "main",
    "make",
    "make test",
    "no",
    "npm test",
    "prefix+y",
    "pwd",
    "pytest",
    "true",
    "uv sync",
    "yes",
    "/woy",
})

_GENERIC_HYPHEN_WORDS = frozenset({
    "cross-session",
    "dry-run",
    "end-to-end",
    "follow-up",
    "multi-select",
    "non-blocking",
    "one-off",
    "pre-commit",
    "re-run",
    "read-only",
    "waiting-on-you",
})

_URL_RE = re.compile(r"https?://[^\s<>()\[\]\"'`]+", re.IGNORECASE)
_GH_PR_ISSUE_PATH_RE = re.compile(
    r"^/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/(pull|issues)/(\d+)(?:/(?:files|commits|checks))?/?$",
    re.IGNORECASE,
)
_GH_RUN_PATH_RE = re.compile(
    r"^/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/actions/runs/(\d{6,})(?:/job/\d+)?/?$",
    re.IGNORECASE,
)
_REPO_PR_RE = re.compile(r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\b")
_EXPLICIT_PR_RE = re.compile(r"\b(?:pr|pull\s+request|issue)\s*#?(\d+)\b", re.IGNORECASE)
_BARE_HASH_NUM_RE = re.compile(r"(?<![A-Za-z0-9/_-])#(\d{2,})\b")
_RUN_ID_RE = re.compile(r"\brun(?:\s+id)?\s*[:=#]?\s*(\d{6,})\b", re.IGNORECASE)
_SCRO_APPROVAL_RE = re.compile(
    r"\bscro\s+approval\s+(?:wait|approve|deny|show|status)\s+([A-Za-z0-9_-]{4,})\b",
    re.IGNORECASE,
)
_LABELED_ID_RE = re.compile(
    r"\b(?:approval|request|job|deploy|deployment)\s*(?:id|#)?\s*[:=#]?\s*([A-Za-z0-9][A-Za-z0-9_-]{5,})\b",
    re.IGNORECASE,
)
_PREFIXED_ID_RE = re.compile(r"\b(?:apr|appr|req|job|dep|tx|tok)[_-][A-Za-z0-9]{5,}\b", re.IGNORECASE)
_UUID_RE = re.compile(
    r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b",
    re.IGNORECASE,
)
_DAVID_CMD_RE = re.compile(r"\bdavid-cmd\s+(?:wait|create|run)\s+([A-Za-z0-9][A-Za-z0-9_-]+)\b", re.IGNORECASE)
_LOCAL_BIN_RE = re.compile(r"(?:~|\$HOME|/Users/[^/\s]+|/home/[^/\s]+)/\.local/bin/([A-Za-z0-9][A-Za-z0-9_-]+)")
_RUN_HYPHEN_CMD_RE = re.compile(r"\brun\s+`?([a-z][a-z0-9]*(?:-[a-z0-9]+)+)`?", re.IGNORECASE)
_BACKTICK_RE = re.compile(r"`([^`\n]{3,120})`")
_TRACKING_PARAMS = frozenset({"fbclid", "gclid"})


@dataclass(frozen=True)
class _DupFeatures:
    norm_title: str
    norm_detail: str
    title_tokens: frozenset[str]
    urls: frozenset[str]
    repo_pr_refs: frozenset[tuple[str, str]]
    bare_pr_nums: frozenset[str]
    run_ids: frozenset[str]
    approval_ids: frozenset[str]
    commands: frozenset[str]


def _normalize_prose(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _normalize_url(raw_url: str) -> tuple[str, tuple[str, str] | None, str | None]:
    trimmed = raw_url.rstrip(".,;:!?)]}")
    parts = urlsplit(trimmed)
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    port = parts.port
    if port is not None and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    path = parts.path.rstrip("/")
    repo_pr: tuple[str, str] | None = None
    run_id: str | None = None
    if host == "github.com":
        pr_match = _GH_PR_ISSUE_PATH_RE.match(path)
        if pr_match is not None:
            repo = pr_match.group(1).lower()
            kind = pr_match.group(2).lower()
            num = pr_match.group(3)
            repo_pr = (repo, num)
            path = f"/{repo}/{kind}/{num}"
        else:
            run_match = _GH_RUN_PATH_RE.match(path)
            if run_match is not None:
                repo = run_match.group(1).lower()
                run_id = run_match.group(2)
                path = f"/{repo}/actions/runs/{run_id}"
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    query = urlencode(query_pairs)
    normalized = urlunsplit((scheme, netloc, path, query, ""))
    return normalized, repo_pr, run_id


def _extract_dup_features(title: str, detail: str | None) -> _DupFeatures:
    norm_title = _normalize_prose(title)
    norm_detail = _normalize_prose(detail) if detail else ""
    title_tokens = frozenset(
        tok for tok in norm_title.split() if (len(tok) >= 2 or tok.isdigit()) and tok not in _STOPWORDS
    )
    full_text = f"{title}\n{detail}" if detail else title

    urls: set[str] = set()
    repo_pr_refs: set[tuple[str, str]] = set()
    bare_pr_nums: set[str] = set()
    run_ids: set[str] = set()
    approval_ids: set[str] = set()
    commands: set[str] = set()

    for match in _URL_RE.finditer(full_text):
        norm_url, repo_pr, run_id = _normalize_url(match.group(0))
        if norm_url:
            urls.add(norm_url)
        if repo_pr is not None:
            repo_pr_refs.add(repo_pr)
            bare_pr_nums.add(repo_pr[1])
        if run_id is not None:
            run_ids.add(run_id)

    for match in _REPO_PR_RE.finditer(full_text):
        repo = match.group(1).lower()
        num = match.group(2)
        repo_pr_refs.add((repo, num))
        bare_pr_nums.add(num)

    for match in _EXPLICIT_PR_RE.finditer(full_text):
        bare_pr_nums.add(match.group(1))

    for match in _BARE_HASH_NUM_RE.finditer(full_text):
        bare_pr_nums.add(match.group(1))

    for match in _RUN_ID_RE.finditer(full_text):
        run_ids.add(match.group(1))

    for match in _SCRO_APPROVAL_RE.finditer(full_text):
        approval_ids.add(match.group(1).lower())

    for match in _LABELED_ID_RE.finditer(full_text):
        token = match.group(1).lower()
        if any(ch.isdigit() for ch in token):
            approval_ids.add(token)

    for match in _PREFIXED_ID_RE.finditer(full_text):
        approval_ids.add(match.group(0).lower())

    for match in _UUID_RE.finditer(full_text):
        approval_ids.add(match.group(0).lower())

    for match in _DAVID_CMD_RE.finditer(full_text):
        commands.add(match.group(1).lower())

    for match in _LOCAL_BIN_RE.finditer(full_text):
        commands.add(match.group(1).lower())

    for match in _RUN_HYPHEN_CMD_RE.finditer(full_text):
        word = match.group(1).lower()
        if word not in _GENERIC_HYPHEN_WORDS:
            commands.add(word)

    for match in _BACKTICK_RE.finditer(full_text):
        span = " ".join(match.group(1).strip().split())
        if span.startswith("$ "):
            span = span[2:].strip()
        lowered = span.lower()
        if not lowered or lowered in _GENERIC_COMMANDS or lowered.startswith("-"):
            continue
        if " " in lowered or (("_" in lowered or "-" in lowered) and len(lowered) >= 4 and lowered not in _GENERIC_HYPHEN_WORDS):
            commands.add(lowered)

    return _DupFeatures(
        norm_title=norm_title,
        norm_detail=norm_detail,
        title_tokens=title_tokens,
        urls=frozenset(urls),
        repo_pr_refs=frozenset(repo_pr_refs),
        bare_pr_nums=frozenset(bare_pr_nums),
        run_ids=frozenset(run_ids),
        approval_ids=frozenset(approval_ids),
        commands=frozenset(commands),
    )


def match_duplicate_reasons(title: str, detail: str | None, existing: WaitingItem) -> tuple[str, ...]:
    """Return human-readable duplicate reasons when `(title, detail)` likely duplicates `existing`, else `()`."""
    cand = _extract_dup_features(title, detail)
    other = _extract_dup_features(existing.title, existing.detail)
    reasons: list[str] = []

    shared_urls = sorted(cand.urls & other.urls)
    if shared_urls:
        reasons.append(f"matching URL {shared_urls[0]}")

    pr_conflict = False
    if cand.repo_pr_refs and other.repo_pr_refs:
        shared_repo_prs = sorted(cand.repo_pr_refs & other.repo_pr_refs)
        if shared_repo_prs:
            repo, num = shared_repo_prs[0]
            reasons.append(f"matching PR/issue {repo}#{num}")
        else:
            pr_conflict = True
    elif cand.bare_pr_nums and other.bare_pr_nums:
        shared_nums = sorted(cand.bare_pr_nums & other.bare_pr_nums)
        if shared_nums:
            reasons.append(f"matching PR/issue #{shared_nums[0]}")
        else:
            pr_conflict = True

    shared_runs = sorted(cand.run_ids & other.run_ids)
    if shared_runs:
        reasons.append(f"matching run ID {shared_runs[0]}")

    shared_ids = sorted(cand.approval_ids & other.approval_ids)
    if shared_ids:
        reasons.append(f"matching ID {shared_ids[0]}")

    shared_cmds = sorted(cand.commands & other.commands)
    if shared_cmds:
        reasons.append(f"matching command `{shared_cmds[0]}`")

    if reasons:
        return tuple(reasons)

    # Disjoint explicit identifiers of the same kind mean two distinct targets (e.g. PR #42 vs PR #43).
    has_conflict = (
        pr_conflict
        or (bool(cand.run_ids) and bool(other.run_ids) and not shared_runs)
        or (bool(cand.approval_ids) and bool(other.approval_ids) and not shared_ids)
        or (bool(cand.urls) and bool(other.urls) and not shared_urls)
        or (bool(cand.commands) and bool(other.commands) and not shared_cmds)
    )
    if has_conflict:
        return ()

    if cand.norm_title and len(cand.norm_title) >= 3 and cand.norm_title == other.norm_title:
        return ("same title",)

    if cand.title_tokens and other.title_tokens:
        shared_tokens = cand.title_tokens & other.title_tokens
        union_tokens = cand.title_tokens | other.title_tokens
        min_len = min(len(cand.title_tokens), len(other.title_tokens))
        if (len(shared_tokens) >= 2 and len(shared_tokens) / len(union_tokens) >= 0.6) or (
            min_len >= 3 and len(shared_tokens) / min_len >= 0.8
        ):
            return ("similar title",)

    if cand.norm_detail and len(cand.norm_detail) >= 24 and cand.norm_detail == other.norm_detail:
        return ("same detail",)

    return ()


def _normalize_epoch_seconds(raw: object) -> float:
    if not isinstance(raw, (int, float)) or isinstance(raw, bool):
        return 0.0
    value = float(raw)
    if value > 1e11:
        return value / 1000.0
    return value


def _load_claude_open_entries(now: float) -> list[OpenItemEntry]:
    """Read open Claude Code items mirrored to `claude-open.json` (read-only, non-fatal on missing/corrupt)."""
    path = claude_open_file_path()
    if not path.is_file():
        return []
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict):
        return []
    sessions = raw.get("sessions")
    if not isinstance(sessions, dict):
        return []
    cutoff = now - SAVED_FOR_SECONDS
    entries: list[OpenItemEntry] = []
    for session_id, sess_val in sessions.items():
        if not isinstance(session_id, str) or not isinstance(sess_val, dict):
            continue
        saved_at = _normalize_epoch_seconds(sess_val.get("savedAt"))
        if saved_at > 0.0 and saved_at < cutoff:
            continue
        sess_pane = clean_text(sess_val.get("paneId"))
        sess_herdr = clean_text(sess_val.get("herdrSession"))
        sess_cwd = clean_text(sess_val.get("cwd"))
        raw_items = sess_val.get("items")
        if not isinstance(raw_items, list):
            continue
        for raw_item in raw_items:
            if not isinstance(raw_item, dict):
                continue
            item_dict = dict(raw_item)
            item_dict.setdefault("conversationId", session_id)
            if sess_pane is not None:
                item_dict.setdefault("paneId", sess_pane)
            if sess_herdr is not None:
                item_dict.setdefault("herdrSession", sess_herdr)
            if sess_cwd is not None:
                item_dict.setdefault("cwd", sess_cwd)
            if "createdAt" in item_dict:
                item_dict["createdAt"] = _normalize_epoch_seconds(item_dict.get("createdAt"))
            parsed = WaitingItem.from_dict(item_dict)
            if parsed is not None and (parsed.created_at == 0.0 or parsed.created_at >= cutoff):
                entries.append(OpenItemEntry(item=parsed, harness="claude"))
    return entries


def find_duplicate_items(
    title: str,
    detail: str | None = None,
    *,
    entries: Sequence[OpenItemEntry] | None = None,
) -> list[DuplicateMatch]:
    """Scan open items across all sessions in the shared store for likely duplicates of `(title, detail)`."""
    cleaned_title = clean_text(title)
    if cleaned_title is None:
        return []
    cleaned_detail = clean_text(detail)
    pool = list_all_open_entries() if entries is None else entries
    matches: list[DuplicateMatch] = []
    for entry in pool:
        reasons = match_duplicate_reasons(cleaned_title, cleaned_detail, entry.item)
        if reasons:
            matches.append(DuplicateMatch(item=entry.item, reasons=reasons, harness=entry.harness))
    return matches


def _clean_choice_indices(value: object, max_options: int | None = None) -> tuple[int, ...]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        return ()
    seen: set[int] = set()
    for entry in value:
        if isinstance(entry, bool) or not isinstance(entry, int) or entry < 0:
            continue
        if max_options is not None and entry >= max_options:
            continue
        seen.add(entry)
    return tuple(sorted(seen))


def _empty_state() -> StoreState:
    return StoreState(
        items=[],
        pending_answers=[],
        pane_sessions={},
        pending_notices=[],
        drafts={},
        pending_tool_calls=[],
        draft_choices={},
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
            for k in ("conversationId", "cwd", "herdrSession", "syncedCount"):
                v = clean_text(session_val.get(k))
                if v is not None:
                    entry_map[k] = v
            if entry_map:
                pane_sessions[pane_key] = entry_map

    # Drafts (typed-but-unsent notes, images, and toggled multi-select choices) belong to open items only;
    # one whose item has left, or expired with it, drops here.
    drafts: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {}
    draft_choices: dict[str, tuple[int, ...]] = {}
    raw_drafts = raw.get("drafts")
    if isinstance(raw_drafts, dict):
        items_by_id = {item.id: item for item in items}
        for draft_id, draft_value in raw_drafts.items():
            if not isinstance(draft_id, str) or draft_id not in items_by_id or not isinstance(draft_value, dict):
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
            owner_item = items_by_id[draft_id]
            if owner_item.multi_select and owner_item.options is not None:
                parsed_choices = _clean_choice_indices(draft_value.get("choices"), len(owner_item.options))
                if parsed_choices:
                    draft_choices[draft_id] = parsed_choices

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
        draft_choices=draft_choices,
    )


def _save_unlocked(path: Path, state: StoreState) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    draft_ids = state.drafts.keys() | state.draft_choices.keys()
    drafts_payload: dict[str, dict[str, object]] = {}
    for draft_id in draft_ids:
        draft_notes, draft_images = state.drafts.get(draft_id, ((), ()))
        chosen = state.draft_choices.get(draft_id, ())
        entry_payload: dict[str, object] = {}
        if draft_notes:
            entry_payload["notes"] = list(draft_notes)
            entry_payload["note"] = draft_notes[0] if len(draft_notes) == 1 else _format_bullet_notes(draft_notes)
        if draft_images:
            entry_payload["images"] = list(draft_images)
        if chosen:
            entry_payload["choices"] = list(chosen)
        if entry_payload:
            drafts_payload[draft_id] = entry_payload
    payload: dict[str, object] = {
        "version": 1,
        "items": [item.to_dict() for item in state.items],
        "pendingAnswers": [ans.to_dict() for ans in state.pending_answers],
        "pendingNotices": [notice.to_dict() for notice in state.pending_notices],
        "paneSessions": state.pane_sessions,
        "drafts": drafts_payload,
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


@contextlib.contextmanager
def _try_locked_state(now: float | None = None) -> Iterator[tuple[Path, StoreState] | None]:
    path = state_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN):
                yield None
                return
            raise
        try:
            current_time = time.time() if now is None else now
            state = _load_unlocked(path, current_time)
            yield path, state
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def current_herdr_session(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the active herdr session name from HERDR_SESSION or HERDR_SOCKET_PATH, else None."""
    env = os.environ if environ is None else environ
    explicit = clean_text(env.get("HERDR_SESSION"))
    if explicit is not None:
        return explicit
    sock_raw = clean_text(env.get("HERDR_SOCKET_PATH"))
    if sock_raw is None:
        return None
    sock = Path(os.path.realpath(sock_raw))
    if sock.name != "herdr.sock":
        return None
    if sock.parent.parent.name == "sessions" and sock.parent.name:
        return clean_text(sock.parent.name)
    return "default"


def pane_session_key(pane_id: str, herdr_session: str | None = None) -> str:
    cleaned_session = clean_text(herdr_session)
    if cleaned_session is not None and cleaned_session != "default":
        return f"{cleaned_session}/{pane_id}"
    return pane_id


def item_pane_key(pane_id: str | None, herdr_session: str | None = None) -> str | None:
    cleaned_pane = clean_text(pane_id)
    if cleaned_pane is None:
        return None
    return pane_session_key(cleaned_pane, herdr_session)


def split_pane_session_key(
    pane_key: str,
    entry: Mapping[str, str] | None = None,
) -> tuple[str, str | None]:
    entry_session = clean_text(entry.get("herdrSession")) if entry is not None else None
    if "/" in pane_key:
        prefix, pane_id = pane_key.split("/", 1)
        return pane_id, entry_session or clean_text(prefix)
    return pane_key, entry_session


def _lookup_pane_session_entry(
    sessions: Mapping[str, dict[str, str]],
    pane_id: str | None,
    herdr_session: str | None = None,
) -> dict[str, str] | None:
    cleaned_pane = clean_text(pane_id)
    if cleaned_pane is None:
        return None
    cleaned_session = clean_text(herdr_session)
    key = pane_session_key(cleaned_pane, cleaned_session)
    direct = sessions.get(key)
    if isinstance(direct, dict):
        if cleaned_session is not None and key == cleaned_pane:
            direct_sess = clean_text(direct.get("herdrSession"))
            if direct_sess is not None and direct_sess != cleaned_session:
                return None
        return direct
    if cleaned_session is None:
        bare = sessions.get(cleaned_pane)
        return bare if isinstance(bare, dict) else None
    return None


def _same_pane(
    item_pane: str | None,
    item_session: str | None,
    pane_id: str | None,
    herdr_session: str | None,
) -> bool:
    if item_pane is None or pane_id is None or item_pane != pane_id:
        return False
    s1 = clean_text(item_session)
    s2 = clean_text(herdr_session)
    if s1 is not None and s2 is not None:
        return s1 == s2
    if s1 is not None:
        return s1 == "default"
    if s2 is not None:
        return s2 == "default"
    return True


def _herdr_session_args(herdr_session: str | None) -> list[str]:
    cleaned = clean_text(herdr_session)
    return ["--session", cleaned] if cleaned is not None else []


def _herdr_bin() -> str | None:
    if os.environ.get("WAITING_ON_YOU_SKIP_HERDR") == "1":
        return None
    env_bin = clean_text(os.environ.get("HERDR_BIN_PATH"))
    if env_bin is not None and Path(env_bin).is_file():
        return env_bin
    return shutil.which("herdr")


@dataclass
class _HerdrBudget:
    timeout: float
    tripped: bool = False


_HERDR_BUDGET: contextvars.ContextVar[_HerdrBudget | None] = contextvars.ContextVar(
    "waiting_on_you_herdr_budget",
    default=None,
)


@contextlib.contextmanager
def herdr_budget(*, timeout: float) -> Iterator[None]:
    """Scope a tighter timeout and timeout circuit breaker for `herdr` CLI calls in this context."""
    token = _HERDR_BUDGET.set(_HerdrBudget(timeout=timeout))
    try:
        yield
    finally:
        _HERDR_BUDGET.reset(token)


def _run_herdr(cmd: list[str]) -> subprocess.CompletedProcess[str] | None:
    budget = _HERDR_BUDGET.get()
    if budget is not None and budget.tripped:
        return None
    timeout: int | float = budget.timeout if budget is not None else 2
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        if budget is not None:
            budget.tripped = True
        return None
    except (OSError, subprocess.SubprocessError):
        return None


def _run_herdr_quiet(cmd: list[str]) -> None:
    budget = _HERDR_BUDGET.get()
    if budget is not None and budget.tripped:
        return
    timeout: int | float = budget.timeout if budget is not None else 2
    try:
        subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        if budget is not None:
            budget.tripped = True
    except (OSError, subprocess.SubprocessError):
        pass


def sync_herdr_pane(
    pane_id: str | None,
    open_count: int,
    *,
    herdr_session: str | None = None,
) -> None:
    if pane_id is None:
        return
    herdr = _herdr_bin()
    if herdr is None:
        return
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    cmd = [herdr, *_herdr_session_args(resolved_session), "pane", "report-metadata", pane_id, "--source", HERDR_SOURCE]
    if open_count > 0:
        cmd.extend(["--token", f"{HERDR_TOKEN}={open_count}"])
    else:
        cmd.extend(["--clear-token", HERDR_TOKEN])
    _run_herdr_quiet(cmd)


def _sync_herdr_pane_compat(pane_id: str | None, open_count: int, herdr_session: str | None) -> None:
    if herdr_session is None:
        sync_herdr_pane(pane_id, open_count)
    else:
        sync_herdr_pane(pane_id, open_count, herdr_session=herdr_session)


def count_for_pane(
    items: list[WaitingItem],
    pane_id: str,
    *,
    herdr_session: str | None = None,
) -> int:
    return sum(
        1
        for item in items
        if _same_pane(item.pane_id, item.herdr_session, pane_id, herdr_session)
    )


def _update_synced_count(
    pane_sessions: dict[str, dict[str, str]],
    pane_id: str | None,
    herdr_session: str | None,
    open_count: int,
) -> None:
    cleaned_pane = clean_text(pane_id)
    if cleaned_pane is None:
        return
    key = pane_session_key(cleaned_pane, herdr_session)
    existing = pane_sessions.get(key)
    if isinstance(existing, dict):
        updated = dict(existing)
        updated["syncedCount"] = str(open_count)
        pane_sessions[key] = updated


def record_pane_session_if_changed(
    pane_id: str | None,
    conversation_id: str | None,
    cwd: str | None = None,
    *,
    herdr_session: str | None = None,
    nonblocking: bool = False,
) -> None:
    """Fast-path pane_sessions registration for statusline renders: writes only when mapping or sync count changes."""
    cleaned_pane = clean_text(pane_id)
    cleaned_conv = clean_text(conversation_id)
    cleaned_cwd = clean_text(cwd)
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    if cleaned_pane is None or cleaned_conv is None:
        return
    key = pane_session_key(cleaned_pane, resolved_session)
    path = state_file_path()
    if path.exists():
        try:
            raw: object = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict):
            sessions = raw.get("paneSessions")
            raw_items = raw.get("items")
            if isinstance(sessions, dict):
                existing = sessions.get(key)
                if (
                    isinstance(existing, dict)
                    and existing.get("conversationId") == cleaned_conv
                    and (cleaned_cwd is None or existing.get("cwd") == cleaned_cwd)
                    and (resolved_session is None or existing.get("herdrSession") == resolved_session)
                ):
                    needs_item_heal = False
                    expected_count = 0
                    if isinstance(raw_items, list):
                        for raw_item in raw_items:
                            if not isinstance(raw_item, dict):
                                continue
                            item_conv = clean_text(raw_item.get("conversationId"))
                            item_pane = clean_text(raw_item.get("paneId"))
                            item_sess = clean_text(raw_item.get("herdrSession"))
                            if item_conv == cleaned_conv and (
                                item_pane != cleaned_pane
                                or (resolved_session is not None and item_sess != resolved_session)
                            ):
                                needs_item_heal = True
                                break
                            if _same_pane(item_pane, item_sess, cleaned_pane, resolved_session):
                                expected_count += 1
                    if not needs_item_heal and existing.get("syncedCount") == str(expected_count):
                        return
    record_pane_session(
        cleaned_pane,
        cleaned_conv,
        cleaned_cwd,
        herdr_session=resolved_session,
        nonblocking=nonblocking,
    )


def record_pending_tool_call(
    tool: str,
    match_key: str,
    *,
    conversation_id: str | None,
    pane_id: str | None,
    cwd: str | None,
    herdr_session: str | None = None,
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
        herdr_session=clean_text(herdr_session),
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
    *,
    herdr_session: str | None = None,
    nonblocking: bool = False,
) -> int:
    """Record active session for pane_id and return current open count for this session/pane."""
    cleaned_pane = clean_text(pane_id)
    cleaned_conv = clean_text(conversation_id)
    cleaned_cwd = clean_text(cwd)
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    old_panes_to_sync: dict[tuple[str, str | None], int] = {}

    def _apply(path: Path, state: StoreState) -> int:
        if cleaned_pane is not None and cleaned_conv is not None:
            migrated_from: set[tuple[str, str | None]] = set()
            updated_items: list[WaitingItem] = []
            for item in state.items:
                target_sess = resolved_session if resolved_session is not None else item.herdr_session
                if item.conversation_id == cleaned_conv and (
                    item.pane_id != cleaned_pane or item.herdr_session != target_sess
                ):
                    if item.pane_id is not None and not _same_pane(
                        item.pane_id, item.herdr_session, cleaned_pane, target_sess
                    ):
                        migrated_from.add((item.pane_id, item.herdr_session))
                    updated_items.append(replace(item, pane_id=cleaned_pane, herdr_session=target_sess))
                else:
                    updated_items.append(item)
            state.items = updated_items
            state.pending_answers = [
                replace(
                    ans,
                    pane_id=cleaned_pane,
                    herdr_session=resolved_session if resolved_session is not None else ans.herdr_session,
                )
                if ans.conversation_id == cleaned_conv
                and (
                    ans.pane_id != cleaned_pane
                    or (resolved_session is not None and ans.herdr_session != resolved_session)
                )
                else ans
                for ans in state.pending_answers
            ]
            state.pending_notices = [
                replace(
                    notice,
                    pane_id=cleaned_pane,
                    herdr_session=resolved_session if resolved_session is not None else notice.herdr_session,
                )
                if notice.conversation_id == cleaned_conv
                and (
                    notice.pane_id != cleaned_pane
                    or (resolved_session is not None and notice.herdr_session != resolved_session)
                )
                else notice
                for notice in state.pending_notices
            ]
            for old_pane, old_sess in migrated_from:
                cnt = count_for_pane(state.items, old_pane, herdr_session=old_sess)
                old_panes_to_sync[(old_pane, old_sess)] = cnt
                _update_synced_count(state.pane_sessions, old_pane, old_sess, cnt)
        open_count = (
            count_for_pane(state.items, cleaned_pane, herdr_session=resolved_session)
            if cleaned_pane is not None
            else 0
        )
        if cleaned_pane is not None:
            key = pane_session_key(cleaned_pane, resolved_session)
            entry = dict(state.pane_sessions.get(key, {}))
            if cleaned_conv is not None:
                entry["conversationId"] = cleaned_conv
            if cleaned_cwd is not None:
                entry["cwd"] = cleaned_cwd
            if resolved_session is not None:
                entry["herdrSession"] = resolved_session
            if entry:
                entry["syncedCount"] = str(open_count)
                state.pane_sessions[key] = entry
            if key != cleaned_pane and cleaned_conv is not None:
                legacy = state.pane_sessions.get(cleaned_pane)
                if (
                    isinstance(legacy, dict)
                    and clean_text(legacy.get("conversationId")) == cleaned_conv
                    and clean_text(legacy.get("herdrSession")) is None
                ):
                    state.pane_sessions.pop(cleaned_pane, None)
        _stop_orphaned_watches(state, time.time())
        _save_unlocked(path, state)
        return open_count

    if nonblocking:
        with _try_locked_state() as locked:
            if locked is None:
                return 0
            path, state = locked
            open_count = _apply(path, state)
    else:
        with _locked_state() as (path, state):
            open_count = _apply(path, state)
    for (old_pane, old_sess), old_count in old_panes_to_sync.items():
        _sync_herdr_pane_compat(old_pane, old_count, old_sess)
    _sync_herdr_pane_compat(cleaned_pane, open_count, resolved_session)
    return open_count


def add_item(
    title: str,
    detail: str | None = None,
    unblocks: str | None = None,
    options: tuple[str, ...] | None = None,
    multi_select: bool = False,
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
    herdr_session: str | None = None,
    use_environment: bool = True,
    check_duplicates: bool = False,
) -> WaitingItem:
    """Add an item. With `watch`, the `WatchPoller` named by `watch_owner` polls that background task. With
    `route`, `answer_item` sends a pressed option with no note through woy-relay. With `check_duplicates=True`,
    scans open items across all sessions under the state lock and raises `DuplicateItemError` on a match."""
    cleaned_title = clean_text(title)
    if cleaned_title is None:
        raise ValueError("title is required")

    resolved_pane = clean_text(pane_id)
    resolved_conv = clean_text(conversation_id)
    resolved_session = clean_text(herdr_session)
    if use_environment:
        resolved_pane = resolved_pane or clean_text(os.environ.get("HERDR_PANE_ID"))
        resolved_conv = resolved_conv or clean_text(os.environ.get("ANTIGRAVITY_CONVERSATION_ID"))
        resolved_session = resolved_session or current_herdr_session()
    resolved_cwd = clean_text(cwd) or os.getcwd()
    cleaned_watch = clean_text(watch)
    cleaned_detail = clean_text(detail)

    now = time.time()
    with _locked_state(now) as (path, state):
        if check_duplicates:
            all_entries = [OpenItemEntry(item=existing) for existing in state.items]
            all_entries.extend(_load_claude_open_entries(now))
            dup_matches = find_duplicate_items(cleaned_title, cleaned_detail, entries=all_entries)
            if dup_matches:
                raise DuplicateItemError(tuple(dup_matches))
        if resolved_conv is None and resolved_pane is not None:
            recorded_entry = _lookup_pane_session_entry(state.pane_sessions, resolved_pane, resolved_session)
            if recorded_entry is not None:
                resolved_conv = clean_text(recorded_entry.get("conversationId"))
                if resolved_session is None:
                    resolved_session = clean_text(recorded_entry.get("herdrSession"))
        if resolved_session is None and resolved_conv is not None:
            for pane_key, entry in state.pane_sessions.items():
                if clean_text(entry.get("conversationId")) == resolved_conv:
                    rec_pane, rec_sess = split_pane_session_key(pane_key, entry)
                    if resolved_pane is None or rec_pane == resolved_pane:
                        resolved_pane = resolved_pane or rec_pane
                        resolved_session = rec_sess
                        if resolved_session is not None:
                            break
        existing_ids = {item.id for item in state.items}
        item_id = secrets.token_hex(3)
        while item_id in existing_ids:
            item_id = secrets.token_hex(3)
        resolved_multi_select = options is not None and multi_select
        item = WaitingItem(
            id=item_id,
            title=cleaned_title,
            detail=cleaned_detail,
            unblocks=clean_text(unblocks),
            options=options,
            multi_select=resolved_multi_select,
            text_answer=(options is None and text_answer),
            markdown=markdown,
            created_at=now,
            pane_id=resolved_pane,
            herdr_session=resolved_session,
            conversation_id=resolved_conv,
            cwd=resolved_cwd,
            watch=cleaned_watch,
            dismiss_on=dismiss_on if cleaned_watch is not None else None,
            watch_state=WATCH_RUNNING if cleaned_watch is not None else None,
            watch_owner=clean_text(watch_owner) if cleaned_watch is not None else None,
            route=route if (options is not None and not resolved_multi_select) else None,
        )
        state.items.append(item)
        open_count = (
            count_for_pane(state.items, resolved_pane, herdr_session=resolved_session)
            if resolved_pane is not None
            else 0
        )
        _update_synced_count(state.pane_sessions, resolved_pane, resolved_session, open_count)
        _save_unlocked(path, state)
    _sync_herdr_pane_compat(resolved_pane, open_count, resolved_session)
    return item


def is_item_owned_by(
    item: WaitingItem,
    *,
    conversation_id: str | None = None,
    pane_id: str | None = None,
    herdr_session: str | None = None,
) -> bool:
    """Whether `item` belongs to the caller identified by `(conversation_id, pane_id, herdr_session)`.

    When both `conversation_id` and `pane_id` are None (unscoped CLI/user caller), returns True.
    """
    cleaned_conv = clean_text(conversation_id)
    cleaned_pane = clean_text(pane_id)
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    if cleaned_conv is not None:
        if item.conversation_id is not None:
            return item.conversation_id == cleaned_conv
        if cleaned_pane is not None:
            return _same_pane(item.pane_id, item.herdr_session, cleaned_pane, resolved_session)
        return False
    if cleaned_pane is not None:
        return _same_pane(item.pane_id, item.herdr_session, cleaned_pane, resolved_session)
    return True


def resolve_item(
    item_id: str,
    *,
    conversation_id: str | None = None,
    pane_id: str | None = None,
    herdr_session: str | None = None,
) -> WaitingItem | None:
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
                and is_item_owned_by(
                    item,
                    conversation_id=conversation_id,
                    pane_id=pane_id,
                    herdr_session=herdr_session,
                )
            ):
                removed = item
            else:
                remaining.append(item)
        if removed is not None:
            state.items = remaining
            state.drafts.pop(removed.id, None)
            state.draft_choices.pop(removed.id, None)
            if removed.pane_id is not None:
                open_count = count_for_pane(
                    state.items,
                    removed.pane_id,
                    herdr_session=removed.herdr_session,
                )
                _update_synced_count(
                    state.pane_sessions,
                    removed.pane_id,
                    removed.herdr_session,
                    open_count,
                )
            _save_unlocked(path, state)
    if removed is not None:
        _sync_herdr_pane_compat(removed.pane_id, open_count, removed.herdr_session)
    return removed


def resolve_conversation_items(conversation_id: str) -> int:
    """Remove all open items and pending answers for a deleted conversation."""
    cleaned_conv = clean_text(conversation_id)
    if cleaned_conv is None:
        return 0
    affected_panes: dict[tuple[str, str | None], int] = {}
    removed_count = 0
    with _locked_state() as (path, state):
        kept_items: list[WaitingItem] = []
        removed_panes: set[tuple[str, str | None]] = set()
        for item in state.items:
            if item.conversation_id == cleaned_conv:
                removed_count += 1
                if item.pane_id is not None:
                    removed_panes.add((item.pane_id, item.herdr_session))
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
                state.draft_choices.pop(draft_id, None)
            state.pending_answers = kept_answers
            state.pending_notices = kept_notices
            for pane, sess in removed_panes:
                cnt = count_for_pane(state.items, pane, herdr_session=sess)
                affected_panes[(pane, sess)] = cnt
                _update_synced_count(state.pane_sessions, pane, sess, cnt)
            _save_unlocked(path, state)
    for (pane, sess), open_count in affected_panes.items():
        _sync_herdr_pane_compat(pane, open_count, sess)
    return removed_count


def _filter_items(
    items: list[WaitingItem],
    *,
    pane_id: str | None,
    conversation_id: str | None,
    all_panes: bool,
    resolved_session: str | None,
) -> list[WaitingItem]:
    if all_panes:
        return list(items)
    matched: list[WaitingItem] = []
    for item in items:
        if conversation_id is not None and item.conversation_id == conversation_id:
            matched.append(item)
        elif _same_pane(item.pane_id, item.herdr_session, pane_id, resolved_session):
            matched.append(item)
    return matched


def _has_orphaned_watch(state: StoreState) -> bool:
    checked: set[str | None] = set()
    for item in state.items:
        if item.watch_state != WATCH_RUNNING or item.watch_owner in checked:
            continue
        checked.add(item.watch_owner)
        if not _owner_alive(item.watch_owner):
            return True
    return False


def list_items(
    *,
    pane_id: str | None = None,
    conversation_id: str | None = None,
    all_panes: bool = False,
    herdr_session: str | None = None,
    nonblocking: bool = False,
) -> list[WaitingItem]:
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    if nonblocking:
        now = time.time()
        path = state_file_path()
        state = _load_unlocked(path, now)
        if _has_orphaned_watch(state):
            with _try_locked_state(now) as locked:
                if locked is not None:
                    locked_path, locked_state = locked
                    if _stop_orphaned_watches(locked_state, now):
                        _save_unlocked(locked_path, locked_state)
                    state = locked_state
        return _filter_items(
            state.items,
            pane_id=pane_id,
            conversation_id=conversation_id,
            all_panes=all_panes,
            resolved_session=resolved_session,
        )
    with _locked_state() as (path, state):
        if _stop_orphaned_watches(state, time.time()):
            _save_unlocked(path, state)
        return _filter_items(
            state.items,
            pane_id=pane_id,
            conversation_id=conversation_id,
            all_panes=all_panes,
            resolved_session=resolved_session,
        )


def list_all_open_entries() -> list[OpenItemEntry]:
    """Return every currently open item across all sessions in the shared store and read-only peer snapshots."""
    now = time.time()
    with _locked_state(now) as (path, state):
        if _stop_orphaned_watches(state, now):
            _save_unlocked(path, state)
        entries = [OpenItemEntry(item=item) for item in state.items]
    entries.extend(_load_claude_open_entries(now))
    return entries


def find_open_entry(item_id: str) -> OpenItemEntry | None:
    """Look up an open item by id across all sessions (including read-only peer snapshots)."""
    cleaned_id = clean_text(item_id)
    if cleaned_id is None:
        return None
    for entry in list_all_open_entries():
        if entry.item.id == cleaned_id:
            return entry
    return None


def live_agent_labels() -> tuple[
    dict[str, tuple[str | None, str | None]],
    dict[str, tuple[str | None, str | None]],
]:
    """Best-effort map of live herdr `(agent_name, agent_kind)` keyed by pane key and conversation id."""
    if _herdr_bin() is None:
        return {}, {}
    by_pane: dict[str, tuple[str | None, str | None]] = {}
    by_conv: dict[str, tuple[str | None, str | None]] = {}
    with herdr_budget(timeout=0.5):
        grouped = _herdr_all_live_agents()
    for sess, agents in grouped.items():
        for agent in agents:
            agent_name = clean_text(agent.get("name"))
            agent_kind = clean_text(agent.get("agent"))
            if agent_name is None and agent_kind is None:
                continue
            label = (agent_name, agent_kind)
            pane = clean_text(agent.get("pane_id"))
            if pane is not None:
                by_pane[pane_session_key(pane, sess)] = label
                if sess in (None, "default"):
                    by_pane.setdefault(pane, label)
            conv = _agent_session_value(agent)
            if conv is not None:
                by_conv[conv] = label
    return by_pane, by_conv


def format_owner_tag(
    item: WaitingItem,
    *,
    harness: str | None = None,
    current_conversation_id: str | None = None,
    current_pane_id: str | None = None,
    current_herdr_session: str | None = None,
    agent_labels: tuple[
        dict[str, tuple[str | None, str | None]],
        dict[str, tuple[str | None, str | None]],
    ]
    | None = None,
) -> str:
    """Format an item's owning session/agent/pane tag for cross-session `list(all=True)` and duplicate notices."""
    by_pane, by_conv = agent_labels if agent_labels is not None else ({}, {})
    agent_name: str | None = None
    agent_kind: str | None = None
    pane_key = item_pane_key(item.pane_id, item.herdr_session)
    if pane_key is not None and pane_key in by_pane:
        agent_name, agent_kind = by_pane[pane_key]
    elif item.conversation_id is not None and item.conversation_id in by_conv:
        agent_name, agent_kind = by_conv[item.conversation_id]
    kind = agent_kind or harness

    parts: list[str] = []
    if (
        harness is None
        and (clean_text(current_conversation_id) is not None or clean_text(current_pane_id) is not None)
        and is_item_owned_by(
            item,
            conversation_id=current_conversation_id,
            pane_id=current_pane_id,
            herdr_session=current_herdr_session,
        )
    ):
        parts.append("this session")
    if agent_name is not None and kind is not None:
        parts.append(f"agent: {agent_name} ({kind})")
    elif agent_name is not None:
        parts.append(f"agent: {agent_name}")
    elif kind is not None:
        parts.append(f"agent: {kind}")
    if item.pane_id is not None:
        pane_tag = (
            f"{item.herdr_session}/{item.pane_id}"
            if item.herdr_session and item.herdr_session != "default"
            else item.pane_id
        )
        parts.append(f"pane: {pane_tag}")
    if item.conversation_id is not None:
        parts.append(f"session: {item.conversation_id}")
    if not parts:
        parts.append(f"cwd: {Path(item.cwd).name}" if item.cwd else "unattributed")
    if item.route is not None:
        parts.append(f"route: {item.route.agent}")
    return ", ".join(parts)


def format_all_items_list(
    entries: Sequence[OpenItemEntry],
    *,
    current_conversation_id: str | None = None,
    current_pane_id: str | None = None,
    current_herdr_session: str | None = None,
) -> str:
    """Render `list(all=True)` output with owning session/agent/pane metadata for every open item."""
    if not entries:
        return "Nothing waiting on you."
    labels = live_agent_labels()
    lines: list[str] = []
    for entry in entries:
        owner = format_owner_tag(
            entry.item,
            harness=entry.harness,
            current_conversation_id=current_conversation_id,
            current_pane_id=current_pane_id,
            current_herdr_session=current_herdr_session,
            agent_labels=labels,
        )
        watch_line = watch_status_line(entry.item)
        meta = f"owner: {owner}; {watch_line}" if watch_line else f"owner: {owner}"
        lines.append(f"- [{entry.item.id}] {entry.item.title} ({meta})")
    return "\n".join(lines)


def format_duplicate_warning(
    matches: Sequence[DuplicateMatch],
    *,
    current_conversation_id: str | None = None,
    current_pane_id: str | None = None,
    current_herdr_session: str | None = None,
    list_hint: str = "list(all: true)",
    override_hint: str = "add with allowDuplicate: true",
) -> str:
    """Format a structured rejection message when `add` matches existing open item(s)."""
    labels = live_agent_labels()
    lines = ["Not added: possible duplicate of existing open waiting-on-you item(s):"]
    for match in matches:
        owner = format_owner_tag(
            match.item,
            harness=match.harness,
            current_conversation_id=current_conversation_id,
            current_pane_id=current_pane_id,
            current_herdr_session=current_herdr_session,
            agent_labels=labels,
        )
        reasons_text = ", ".join(match.reasons)
        lines.append(f"- [{match.item.id}] {match.item.title} (owner: {owner}; matched: {reasons_text})")
    lines.append(
        f"Check whether that existing item already covers your ask (or call {list_hint} to inspect all open items). "
        f"If this is a distinct ask, call {override_hint}."
    )
    return "\n".join(lines)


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


def load_draft_choices() -> dict[str, tuple[int, ...]]:
    """Unsent toggled option indices by item id for multi-select items."""
    with _locked_state() as (_path, state):
        return dict(state.draft_choices)


def save_draft_choices(item_id: str, choices: Sequence[int] = ()) -> None:
    """Replace an item's unsent multi-select choice indices; an empty sequence clears them."""
    cleaned_id = clean_text(item_id)
    if cleaned_id is None:
        return
    with _locked_state() as (path, state):
        owner = next((item for item in state.items if item.id == cleaned_id), None)
        max_options = len(owner.options) if owner is not None and owner.multi_select and owner.options is not None else 0
        cleaned = _clean_choice_indices(list(choices), max_options) if max_options > 0 else ()
        if not cleaned:
            state.draft_choices.pop(cleaned_id, None)
        else:
            state.draft_choices[cleaned_id] = cleaned
        _save_unlocked(path, state)


def _clean_choices(choice: str | None = None, choices: Sequence[str] = ()) -> tuple[str, ...]:
    out: list[str] = []
    cleaned_single = clean_text(choice)
    if cleaned_single is not None:
        out.append(cleaned_single)
    for entry in choices:
        cleaned = clean_text(entry)
        if cleaned is not None and cleaned not in out:
            out.append(cleaned)
    return tuple(out)


def format_answer_message(
    item: WaitingItem,
    *,
    choice: str | None = None,
    choices: Sequence[str] = (),
    note: str | None = None,
    notes: Sequence[str] = (),
    note_alone: bool = False,
    images: tuple[str, ...] = (),
) -> str:
    cleaned_choices = _clean_choices(choice, choices)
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
    if cleaned_choices:
        picked = ", ".join(f'"{entry}"' for entry in cleaned_choices)
        lines.append(f"The user picked {picked} {head}")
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
    elif item.multi_select:
        raise ValueError("at least one choice is required")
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


def _herdr_pane_agent(
    pane_id: str,
    *,
    herdr_session: str | None = None,
) -> dict[str, object] | None:
    herdr = _herdr_bin()
    if herdr is None:
        return None
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    proc = _run_herdr([herdr, *_herdr_session_args(resolved_session), "agent", "get", pane_id])
    if proc is None or proc.returncode != 0:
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


def _herdr_live_agents(*, herdr_session: str | None = None) -> list[dict[str, object]]:
    herdr = _herdr_bin()
    if herdr is None:
        return []
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    proc = _run_herdr([herdr, *_herdr_session_args(resolved_session), "agent", "list"])
    if proc is None or proc.returncode != 0:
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


def _herdr_live_agents_compat(herdr_session: str | None = None) -> list[dict[str, object]]:
    if herdr_session is None:
        return _herdr_live_agents()
    return _herdr_live_agents(herdr_session=herdr_session)


def _herdr_running_sessions() -> list[str]:
    herdr = _herdr_bin()
    if herdr is None:
        return []
    proc = _run_herdr([herdr, "session", "list", "--json"])
    if proc is None or proc.returncode != 0:
        return []
    try:
        parsed: object = json.loads(proc.stdout)
    except ValueError:
        return []
    if not isinstance(parsed, dict):
        return []
    sessions = parsed.get("sessions")
    if not isinstance(sessions, list):
        return []
    names: list[str] = []
    for entry in sessions:
        if not isinstance(entry, dict) or entry.get("running") is False:
            continue
        name = clean_text(entry.get("name"))
        if name is not None and name not in names:
            names.append(name)
    return names


def _herdr_all_live_agents(
    live_agents: list[dict[str, object]] | None = None,
    *,
    herdr_session: str | None = None,
) -> dict[str | None, list[dict[str, object]]]:
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    if live_agents is not None:
        return {resolved_session: live_agents}
    sessions = _herdr_running_sessions()
    if not sessions:
        return {resolved_session: _herdr_live_agents_compat(resolved_session)}
    if resolved_session is not None and resolved_session not in sessions:
        sessions.append(resolved_session)
    return {sess: _herdr_live_agents_compat(sess) for sess in sessions}


def all_live_herdr_pane_keys(
    agents_by_session: Mapping[str | None, list[dict[str, object]]] | None = None,
) -> set[str]:
    grouped = _herdr_all_live_agents() if agents_by_session is None else agents_by_session
    out: set[str] = set()
    for sess, agents in grouped.items():
        for agent in agents:
            agent_pane = clean_text(agent.get("pane_id"))
            if agent_pane is not None:
                out.add(pane_session_key(agent_pane, sess))
    return out


def _agy_brain_dir() -> Path:
    override = clean_text(os.environ.get("WAITING_ON_YOU_AGY_BRAIN_DIR"))
    if override is not None:
        return Path(override).expanduser()
    return Path.home() / ".gemini" / "antigravity-cli" / "brain"


def _agy_transcript_parent_id(conv_id: str) -> str | None:
    transcript = _agy_brain_dir() / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        with transcript.open("r", encoding="utf-8") as fh:
            first_line = fh.readline(16384)
    except OSError:
        return None
    if not first_line:
        return None
    try:
        parsed: object = json.loads(first_line)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or parsed.get("step_index") != 0 or parsed.get("source") != "SYSTEM":
        return None
    content = parsed.get("content")
    if not isinstance(content, str) or "[Message]" not in content or "sender=" not in content:
        return None
    after = content.split("sender=", 1)[1]
    sender = clean_text(after.split(None, 1)[0]) if after else None
    return sender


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
    via `~/.gemini/antigravity-cli/conversation_summaries.db` (read-only) with transcript fallback.
    Returns `conversation_id` unchanged when it is already a root conversation."""
    conv = clean_text(conversation_id)
    if conv is None:
        return None
    seen: set[str] = {conv}
    current = conv
    db_path = _agy_summaries_db_path()
    conn: sqlite3.Connection | None = None
    if db_path is not None and db_path.is_file():
        with contextlib.suppress(sqlite3.Error):
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.2)
    try:
        cur = conn.cursor() if conn is not None else None
        for _ in range(10):
            parent: str | None = None
            if cur is not None:
                with contextlib.suppress(sqlite3.Error):
                    row = cur.execute(
                        "SELECT parent_conversation_id FROM conversation_summaries WHERE conversation_id = ?",
                        (current,),
                    ).fetchone()
                    if row:
                        parent = clean_text(row[0])
            if parent is None:
                parent = _agy_transcript_parent_id(current)
            if parent is None or parent in seen:
                break
            seen.add(parent)
            current = parent
        return current
    finally:
        if conn is not None:
            conn.close()


def is_agy_subagent(conversation_id: str | None) -> bool:
    conv = clean_text(conversation_id)
    if conv is None:
        return False
    root = agy_root_conversation_id(conv)
    return root is not None and root != conv


def canonical_herdr_pane(
    pane_id: str | None,
    *,
    herdr_session: str | None = None,
) -> str | None:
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
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    proc = _run_herdr([herdr, *_herdr_session_args(resolved_session), "pane", "get", cleaned])
    if proc is None:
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


def _canonical_herdr_pane_compat(pane_id: str | None, herdr_session: str | None) -> str | None:
    if herdr_session is None:
        return canonical_herdr_pane(pane_id)
    return canonical_herdr_pane(pane_id, herdr_session=herdr_session)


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


def live_herdr_pane_ids(
    live_agents: list[dict[str, object]] | None = None,
    *,
    herdr_session: str | None = None,
) -> set[str]:
    agents = _herdr_live_agents_compat(herdr_session) if live_agents is None else live_agents
    out: set[str] = set()
    for agent in agents:
        agent_pane = clean_text(agent.get("pane_id"))
        if agent_pane is not None:
            out.add(agent_pane)
    return out


def resolve_pane_context_for_conversation(
    conversation_id: str | None,
    *,
    env_pane: str | None = None,
    env_session: str | None = None,
    live_agents: list[dict[str, object]] | None = None,
) -> tuple[str | None, str | None]:
    """Resolve (pane_id, herdr_session) hosting `conversation_id`, guarding against both:
    - a shared `agy server` inheriting another pane's `HERDR_PANE_ID` / `HERDR_SOCKET_PATH`
      (and poisoning herdr's `agent_session` on that server pane), and
    - a moved pane whose shell still carries its pre-move (now-dead) `HERDR_PANE_ID`."""
    conv = clean_text(conversation_id)
    pane = clean_text(env_pane)
    session = clean_text(env_session) if env_session is not None else current_herdr_session()

    agents_cache: dict[str | None, list[dict[str, object]]] = {}
    if live_agents is not None:
        agents_cache[session] = live_agents

    def _agents_for(sess: str | None) -> list[dict[str, object]]:
        if sess not in agents_cache:
            agents_cache[sess] = _herdr_live_agents_compat(sess)
        return agents_cache[sess]

    env_live_ids = live_herdr_pane_ids(_agents_for(session))

    # A moved pane keeps its pre-move HERDR_PANE_ID in the shell env forever. Canonicalize it via
    # `herdr pane get` first (deterministic even while a subagent flips `agent_session`), and drop
    # it if the pane is truly gone.
    if pane is not None and env_live_ids and pane not in env_live_ids:
        canonical = _canonical_herdr_pane_compat(pane, session)
        pane = canonical if canonical is not None and canonical in env_live_ids else None

    if conv is None:
        return pane, session if pane is not None else None

    sessions = dict(_load_unlocked(state_file_path(), time.time()).pane_sessions)

    matched_recorded: list[tuple[str, str | None]] = []
    for pane_key, entry in sessions.items():
        if clean_text(entry.get("conversationId")) == conv:
            matched_recorded.append(split_pane_session_key(pane_key, entry))

    live_matched_recorded: list[tuple[str, str | None]] = []
    dead_matched_recorded: list[tuple[str, str | None]] = []
    for rec_pane, rec_sess in matched_recorded:
        check_sess = rec_sess if rec_sess is not None else session
        rec_live_ids = live_herdr_pane_ids(_agents_for(check_sess))
        if not rec_live_ids or rec_pane in rec_live_ids:
            live_matched_recorded.append((rec_pane, rec_sess))
        else:
            dead_matched_recorded.append((rec_pane, rec_sess))

    if pane is not None:
        for rec_pane, rec_sess in live_matched_recorded:
            if rec_pane == pane and (session is None or rec_sess is None or rec_sess == session):
                return rec_pane, rec_sess or session

    # Client-side statusline renders run in each real pane and record pane_sessions, whereas a
    # shared `agy server` runs hooks (including herdr's own agent_session hook) with the server's
    # inherited HERDR_PANE_ID / HERDR_SOCKET_PATH. Never trust env_pane when pane_sessions says it
    # hosts another conversation.
    if pane is not None:
        recorded_entry = _lookup_pane_session_entry(sessions, pane, session)
        recorded_conv = clean_text(recorded_entry.get("conversationId")) if recorded_entry else None
        if recorded_conv is not None and recorded_conv != conv:
            pane = None
            session = None

    if live_matched_recorded:
        return live_matched_recorded[-1]

    candidate_sessions: list[str | None] = [session]
    if live_agents is None:
        for running_name in _herdr_running_sessions():
            if running_name not in candidate_sessions:
                candidate_sessions.append(running_name)

    moved_candidate: tuple[str, str | None] | None = None
    for cand_sess in candidate_sessions:
        for agent in _agents_for(cand_sess):
            agent_pane = clean_text(agent.get("pane_id"))
            if agent_pane is None:
                continue
            if _agent_session_value(agent) != conv:
                continue
            rec_entry = _lookup_pane_session_entry(sessions, agent_pane, cand_sess)
            recorded_for_agent = clean_text(rec_entry.get("conversationId")) if rec_entry else None
            if recorded_for_agent is None or recorded_for_agent == conv:
                return agent_pane, cand_sess
            if dead_matched_recorded and moved_candidate is None:
                moved_candidate = (agent_pane, cand_sess)

    if moved_candidate is not None:
        return moved_candidate

    if pane is not None:
        live_conv = (
            live_pane_conversation(pane)
            if session is None
            else live_pane_conversation(pane, herdr_session=session)
        )
        if live_conv is not None and live_conv != conv:
            return None, None
        return pane, session

    return None, None


def resolve_pane_for_conversation(
    conversation_id: str | None,
    *,
    env_pane: str | None = None,
    live_agents: list[dict[str, object]] | None = None,
) -> str | None:
    pane, _sess = resolve_pane_context_for_conversation(
        conversation_id,
        env_pane=env_pane,
        live_agents=live_agents,
    )
    return pane


def resolve_client_pane(
    conversation_id: str | None,
    *,
    env_pane: str | None = None,
    herdr_session: str | None = None,
) -> str | None:
    """Resolve the herdr pane for a client-side process (such as `statusline.py`) running directly
    in the user's terminal. A live `env_pane` is authoritative even after `/clear` or `/resume`;
    only a dead `env_pane` (from a pane move) falls back to live conversation lookup."""
    pane = clean_text(env_pane)
    conv = clean_text(conversation_id)
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    live_agents = _herdr_live_agents_compat(resolved_session)
    live_pane_ids = live_herdr_pane_ids(live_agents)
    if pane is not None:
        if not live_pane_ids or pane in live_pane_ids:
            return pane
        canonical = _canonical_herdr_pane_compat(pane, resolved_session)
        if canonical is not None and canonical in live_pane_ids:
            return canonical
    resolved_pane, _sess = resolve_pane_context_for_conversation(
        conv,
        env_pane=None,
        env_session=resolved_session,
        live_agents=live_agents,
    )
    return resolved_pane


def reconcile_herdr_state(
    live_agents: list[dict[str, object]] | None = None,
    *,
    agents_by_session: Mapping[str | None, list[dict[str, object]]] | None = None,
) -> dict[str, int]:
    """Reconcile stored pane bindings and herdr `waiting_on_you` badges against live herdr panes
    across all running herdr sessions:
    - prune dead `paneSessions` entries within each checked session so pre-move pane IDs cannot
      shadow live conversations, without pruning entries belonging to other herdr sessions,
    - migrate open items, pending answers, and pending notices onto a moved conversation's live pane,
    - clear or update drifted `waiting_on_you` badges on shared-store panes."""
    grouped = dict(agents_by_session) if agents_by_session is not None else _herdr_all_live_agents(live_agents)
    live_keys = all_live_herdr_pane_keys(grouped)
    if not live_keys:
        return {"pruned_sessions": 0, "migrated_items": 0, "synced_panes": 0}

    checked_sessions: set[str | None] = set(grouped.keys())
    has_default_scope = None in checked_sessions or "default" in checked_sessions
    default_sess_token: str | None = "default" if "default" in checked_sessions else None

    agent_by_key: dict[str, tuple[str, str | None, dict[str, object], str | None]] = {}
    conv_live_in_grouped: dict[str, tuple[str, str | None]] = {}
    for sess, agents in grouped.items():
        for agent in agents:
            agent_pane = clean_text(agent.get("pane_id"))
            if agent_pane is None:
                continue
            k = pane_session_key(agent_pane, sess)
            aconv = _agent_session_value(agent)
            agent_by_key[k] = (agent_pane, sess, agent, aconv)
            if aconv is not None and aconv not in conv_live_in_grouped:
                conv_live_in_grouped[aconv] = (agent_pane, sess)

    def _effective_sess(raw_sess: str | None) -> str | None:
        if raw_sess is not None:
            return default_sess_token if raw_sess == "default" and None in checked_sessions else raw_sess
        return default_sess_token

    def _in_checked_scope(raw_sess: str | None) -> bool:
        if raw_sess is None or raw_sess == "default":
            return has_default_scope
        return raw_sess in checked_sessions

    snap = _load_unlocked(state_file_path(), time.time())
    root_conv_cache: dict[str, str | None] = {}
    canonical_cache: dict[tuple[str, str | None], str | None] = {}

    def _cached_root_conv(rec_conv: str | None) -> str | None:
        if rec_conv is None:
            return None
        if rec_conv not in root_conv_cache:
            root_conv_cache[rec_conv] = agy_root_conversation_id(rec_conv)
        return root_conv_cache[rec_conv]

    def _cached_canonical_pane(pane_id: str, eff_sess: str | None) -> str | None:
        cache_key = (pane_id, eff_sess)
        if cache_key not in canonical_cache:
            canonical_cache[cache_key] = _canonical_herdr_pane_compat(pane_id, eff_sess)
        return canonical_cache[cache_key]

    # Precompute root-conversation lookups and `herdr pane get` canonicalization outside LOCK_EX
    # from an atomic snapshot so concurrent readers/writers never stall behind external I/O.
    for pane_key, entry in snap.pane_sessions.items():
        raw_pane, raw_sess = split_pane_session_key(pane_key, entry)
        rec_conv = clean_text(entry.get("conversationId"))
        root_conv = _cached_root_conv(rec_conv)
        if raw_sess is None and root_conv is not None and root_conv in conv_live_in_grouped:
            live_p, live_s = conv_live_in_grouped[root_conv]
            if live_p == raw_pane and live_s not in (None, "default"):
                raw_sess = live_s
        if not _in_checked_scope(raw_sess):
            continue
        eff_sess = _effective_sess(raw_sess)
        if pane_session_key(raw_pane, eff_sess) not in live_keys:
            _cached_canonical_pane(raw_pane, eff_sess)

    for obj_pane, obj_sess in (
        *((item.pane_id, item.herdr_session) for item in snap.items),
        *((ans.pane_id, ans.herdr_session) for ans in snap.pending_answers),
        *((notice.pane_id, notice.herdr_session) for notice in snap.pending_notices),
    ):
        if obj_pane is None or not _in_checked_scope(obj_sess):
            continue
        eff_s = _effective_sess(obj_sess)
        if pane_session_key(obj_pane, eff_s) not in live_keys:
            _cached_canonical_pane(obj_pane, eff_s)

    pruned_sessions = 0
    migrated_items = 0
    with _locked_state() as (path, state):
        changed = False
        dead_convs: set[str] = set()
        moved_pane_map: dict[tuple[str, str | None], tuple[str, str | None]] = {}
        live_sessions: dict[str, dict[str, str]] = {}

        for pane_key, entry in state.pane_sessions.items():
            raw_pane, raw_sess = split_pane_session_key(pane_key, entry)
            rec_conv = clean_text(entry.get("conversationId"))
            root_conv = _cached_root_conv(rec_conv)

            # Auto-upgrade legacy unnamespaced entries whose conversation is live in a named session.
            if raw_sess is None and root_conv is not None and root_conv in conv_live_in_grouped:
                live_p, live_s = conv_live_in_grouped[root_conv]
                if live_p == raw_pane and live_s not in (None, "default"):
                    raw_sess = live_s
                    changed = True

            if not _in_checked_scope(raw_sess):
                live_sessions[pane_key] = entry
                continue

            eff_sess = _effective_sess(raw_sess)
            norm_key = pane_session_key(raw_pane, eff_sess)
            if norm_key in live_keys:
                fixed = dict(entry)
                if root_conv is not None and root_conv != rec_conv:
                    fixed["conversationId"] = root_conv
                    changed = True
                if eff_sess is not None and clean_text(fixed.get("herdrSession")) != eff_sess:
                    fixed["herdrSession"] = eff_sess
                    changed = True
                if norm_key != pane_key:
                    changed = True
                live_sessions[norm_key] = fixed
            else:
                pruned_sessions += 1
                changed = True
                if root_conv is not None:
                    dead_convs.add(root_conv)
                canonical = _cached_canonical_pane(raw_pane, eff_sess)
                if canonical is not None and pane_session_key(canonical, eff_sess) in live_keys:
                    moved_pane_map[(raw_pane, raw_sess)] = (canonical, eff_sess)
                    moved_pane_map[(raw_pane, eff_sess)] = (canonical, eff_sess)
                    if root_conv is not None:
                        migrated_entry = dict(entry)
                        migrated_entry["conversationId"] = root_conv
                        if eff_sess is not None:
                            migrated_entry["herdrSession"] = eff_sess
                        live_sessions.setdefault(pane_session_key(canonical, eff_sess), migrated_entry)
        if changed:
            state.pane_sessions = live_sessions

        # Canonicalize any dead item/answer/notice pane_id within its own session via `herdr pane get`.
        dead_refs: set[tuple[str, str | None]] = set()
        for obj_pane, obj_sess in (
            *((item.pane_id, item.herdr_session) for item in state.items),
            *((ans.pane_id, ans.herdr_session) for ans in state.pending_answers),
            *((notice.pane_id, notice.herdr_session) for notice in state.pending_notices),
        ):
            if obj_pane is None or not _in_checked_scope(obj_sess):
                continue
            eff_s = _effective_sess(obj_sess)
            if pane_session_key(obj_pane, eff_s) not in live_keys and (obj_pane, obj_sess) not in moved_pane_map:
                dead_refs.add((obj_pane, obj_sess))

        for dead_pane, dead_sess in dead_refs:
            eff_s = _effective_sess(dead_sess)
            canonical = _cached_canonical_pane(dead_pane, eff_s)
            if canonical is not None and pane_session_key(canonical, eff_s) in live_keys:
                moved_pane_map[(dead_pane, dead_sess)] = (canonical, eff_s)

        dead_item_convs = {
            item.conversation_id
            for item in state.items
            if item.conversation_id is not None
            and (
                item.pane_id is None
                or (
                    _in_checked_scope(item.herdr_session)
                    and pane_session_key(item.pane_id, _effective_sess(item.herdr_session)) not in live_keys
                )
            )
        }
        moved_convs = dead_convs | dead_item_convs

        conv_to_live_pane: dict[str, tuple[str, str | None]] = {}
        for pane_key, entry in state.pane_sessions.items():
            rec_conv = clean_text(entry.get("conversationId"))
            if rec_conv is not None:
                p_id, p_sess = split_pane_session_key(pane_key, entry)
                conv_to_live_pane[rec_conv] = (p_id, p_sess)

        for norm_key, (raw_pane, sess, agent, live_conv) in agent_by_key.items():
            if live_conv is None:
                continue
            existing_owner = conv_to_live_pane.get(live_conv)
            if existing_owner is not None and pane_session_key(existing_owner[0], existing_owner[1]) != norm_key:
                # Another live pane already owns `live_conv` (shared-server poisoning).
                continue
            rec_on_pane = clean_text(state.pane_sessions.get(norm_key, {}).get("conversationId"))
            if rec_on_pane is not None and rec_on_pane != live_conv and live_conv not in moved_convs:
                continue
            conv_to_live_pane[live_conv] = (raw_pane, sess)
            if rec_on_pane != live_conv:
                new_entry = dict(state.pane_sessions.get(norm_key, {}))
                new_entry["conversationId"] = live_conv
                agent_cwd = clean_text(agent.get("cwd"))
                if agent_cwd is not None:
                    new_entry["cwd"] = agent_cwd
                if sess is not None:
                    new_entry["herdrSession"] = sess
                state.pane_sessions[norm_key] = new_entry
                changed = True

        updated_items: list[WaitingItem] = []
        for item in state.items:
            target = (
                moved_pane_map.get((item.pane_id, item.herdr_session))
                if item.pane_id is not None and (item.pane_id, item.herdr_session) in moved_pane_map
                else (conv_to_live_pane.get(item.conversation_id) if item.conversation_id else None)
            )
            if target is not None:
                target_pane, target_sess = target
                next_sess = target_sess if target_sess is not None else item.herdr_session
                if item.pane_id != target_pane or item.herdr_session != next_sess:
                    if item.pane_id != target_pane or not _same_pane(
                        item.pane_id, item.herdr_session, target_pane, next_sess
                    ):
                        migrated_items += 1
                    updated_items.append(replace(item, pane_id=target_pane, herdr_session=next_sess))
                    changed = True
                    continue
            updated_items.append(item)
        state.items = updated_items

        updated_answers: list[PendingAnswer] = []
        for ans in state.pending_answers:
            target = (
                moved_pane_map.get((ans.pane_id, ans.herdr_session))
                if ans.pane_id is not None and (ans.pane_id, ans.herdr_session) in moved_pane_map
                else (conv_to_live_pane.get(ans.conversation_id) if ans.conversation_id else None)
            )
            if target is not None:
                target_pane, target_sess = target
                next_sess = target_sess if target_sess is not None else ans.herdr_session
                if ans.pane_id != target_pane or ans.herdr_session != next_sess:
                    updated_answers.append(replace(ans, pane_id=target_pane, herdr_session=next_sess))
                    changed = True
                    continue
            updated_answers.append(ans)
        state.pending_answers = updated_answers

        updated_notices: list[PendingNotice] = []
        for notice in state.pending_notices:
            target = (
                moved_pane_map.get((notice.pane_id, notice.herdr_session))
                if notice.pane_id is not None and (notice.pane_id, notice.herdr_session) in moved_pane_map
                else (conv_to_live_pane.get(notice.conversation_id) if notice.conversation_id else None)
            )
            if target is not None:
                target_pane, target_sess = target
                next_sess = target_sess if target_sess is not None else notice.herdr_session
                if notice.pane_id != target_pane or notice.herdr_session != next_sess:
                    updated_notices.append(replace(notice, pane_id=target_pane, herdr_session=next_sess))
                    changed = True
                    continue
            updated_notices.append(notice)
        state.pending_notices = updated_notices

        desired_counts: dict[str, tuple[str, str | None, int]] = {}
        for norm_key, (raw_pane, sess, _agent, _aconv) in agent_by_key.items():
            cnt = count_for_pane(state.items, raw_pane, herdr_session=sess)
            desired_counts[norm_key] = (raw_pane, sess, cnt)
            if norm_key in state.pane_sessions and state.pane_sessions[norm_key].get("syncedCount") != str(cnt):
                _update_synced_count(state.pane_sessions, raw_pane, sess, cnt)
                changed = True

        if changed:
            _save_unlocked(path, state)

    synced_panes = 0
    for norm_key, (raw_pane, sess, desired) in desired_counts.items():
        _rp, _rs, agent, _aconv = agent_by_key[norm_key]
        kind = clean_text(agent.get("agent"))
        current_badge = _agent_woy_badge(agent)
        if desired == current_badge:
            continue
        # Never clear a non-shared-store harness's badge (e.g. Claude Code has its own store).
        if desired == 0 and kind is not None and kind not in _SHARED_STORE_AGENT_KINDS:
            continue
        _sync_herdr_pane_compat(raw_pane, desired, sess)
        synced_panes += 1

    return {
        "pruned_sessions": pruned_sessions,
        "migrated_items": migrated_items,
        "synced_panes": synced_panes,
    }


def live_pane_conversation(pane_id: str, *, herdr_session: str | None = None) -> str | None:
    agent = _herdr_pane_agent(pane_id, herdr_session=herdr_session)
    session = agent.get("agent_session") if agent is not None else None
    raw = clean_text(session.get("value")) if isinstance(session, dict) else None
    return agy_root_conversation_id(raw) if raw is not None else None


def _herdr_pane_conversation_id(pane_id: str, *, herdr_session: str | None = None) -> str | None:
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    conv_id = (
        live_pane_conversation(pane_id)
        if resolved_session is None
        else live_pane_conversation(pane_id, herdr_session=resolved_session)
    )
    with _locked_state() as (_path, state):
        sessions = dict(state.pane_sessions)
    recorded_entry = _lookup_pane_session_entry(sessions, pane_id, resolved_session)
    recorded = clean_text(recorded_entry.get("conversationId")) if recorded_entry else None
    if conv_id is not None:
        if recorded is not None and recorded != conv_id:
            target_key = pane_session_key(pane_id, resolved_session)
            other_owners: list[tuple[str, str | None]] = []
            for other_key, entry in sessions.items():
                if other_key != target_key and clean_text(entry.get("conversationId")) == conv_id:
                    other_owners.append(split_pane_session_key(other_key, entry))
            if other_owners:
                for other_pane, other_sess in other_owners:
                    other_live = live_herdr_pane_ids(herdr_session=other_sess)
                    if not other_live or other_pane in other_live:
                        return recorded
        return conv_id
    return recorded


RELAY_TIMEOUT_SECONDS = 60


_WAKE_RECEIVER_KINDS = frozenset({"claude", "codex", "opencode"})
_WAKE_SETTLED_STATUSES = frozenset({"idle", "done"})


def _herdr_pane_screen(pane_id: str, *, herdr_session: str | None = None) -> str | None:
    herdr = _herdr_bin()
    if herdr is None:
        return None
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    proc = _run_herdr(
        [herdr, *_herdr_session_args(resolved_session), "agent", "read", pane_id, "--source", "visible"]
    )
    return proc.stdout if proc is not None and proc.returncode == 0 else None


def _agy_screen_idle(pane_id: str, *, herdr_session: str | None = None) -> bool:
    """True when an Antigravity pane's main loop sits idle at an empty composer.

    herdr reports `working` while an Antigravity background subagent runs even though the main agent is
    idle at `>` and will not fire PreInvocation/Stop hooks until prompted, and reports `idle`/`done`
    even when the user has unsent text in the composer. Antigravity hides `? for shortcuts` below the
    bottom horizontal rule both while its main turn runs (`esc to cancel`) and while the composer holds
    a draft, so requiring `? for shortcuts` directly under the last horizontal rule (with no `esc to
    cancel` below it) distinguishes an idle empty composer from both an active turn and a user draft.
    """
    screen = _herdr_pane_screen(pane_id, herdr_session=herdr_session)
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


def idle_wake_kind(pane_id: str | None, *, herdr_session: str | None = None) -> str | None:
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
    agent = _herdr_pane_agent(pane_id, herdr_session=herdr_session)
    if agent is None:
        return None
    kind = clean_text(agent.get("agent"))
    if kind not in _WAKE_RECEIVER_KINDS and kind not in ("agy", "muse"):
        return None
    status = clean_text(agent.get("agent_status"))
    if kind == "agy":
        if status in _WAKE_SETTLED_STATUSES or status == "working":
            return kind if _agy_screen_idle(pane_id, herdr_session=herdr_session) else None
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
    wake_session = clean_text(item.herdr_session) or current_herdr_session()
    session_args = ["--session", wake_session] if wake_session is not None else []
    attempts: list[list[str]] = [["--type"]] if kind == "agy" else [[]]
    if kind in _WAKE_RECEIVER_KINDS:
        attempts.append(["--type"])
    why = "herdr-send was not run"
    for extra in attempts:
        code, err = _run_wake([sender, *session_args, item.pane_id, message, *extra])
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
    relay_env: dict[str, str] | None = None
    if item.herdr_session is not None:
        relay_env = dict(os.environ)
        relay_env["HERDR_SESSION"] = item.herdr_session
        relay_env["HERDR_MANAGER_SESSION"] = item.herdr_session
    try:
        proc = subprocess.Popen(
            [relay, json.dumps(payload).encode().hex()],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            env=relay_env,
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
        herdr_session=item.herdr_session,
        conversation_id=item.conversation_id,
        cwd=item.cwd,
        images=images,
    )


def answer_item(
    item_id: str,
    *,
    choice: str | None = None,
    choices: Sequence[str] = (),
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
    cleaned_choices = _clean_choices(choice, choices)
    single_choice = cleaned_choices[0] if len(cleaned_choices) == 1 else None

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
            choices=choices,
            note=note,
            notes=notes,
            note_alone=note_alone,
            images=cleaned_images,
        )
        state.items = remaining
        state.drafts.pop(target.id, None)
        state.draft_choices.pop(target.id, None)
        has_notes = clean_text(note) is not None or bool(_clean_notes(notes))
        if target.route is not None:
            if not cleaned_choices:
                why = "the user answered without picking an option"
            elif len(cleaned_choices) > 1:
                why = "the user picked multiple options"
            elif has_notes or cleaned_images:
                why = "the user added a note or an image"
        if target.route is not None and why is not None:
            message = f"{message}\nRouted to {target.route.agent}, not relayed: {why}."
            state.pending_answers.append(_pending_answer(target, message, now, cleaned_images))
        # A routed relay and an idle wake both decide after this block; either appends the pending
        # answer itself when it does not deliver, so an unrouted answer waits for the wake outcome.
        if target.pane_id is not None:
            open_count = count_for_pane(
                state.items,
                target.pane_id,
                herdr_session=target.herdr_session,
            )
            _update_synced_count(
                state.pane_sessions,
                target.pane_id,
                target.herdr_session,
                open_count,
            )
        _save_unlocked(path, state)

    wake_kind = idle_wake_kind(target.pane_id, herdr_session=target.herdr_session) if target.route is None else None
    if target.route is not None and single_choice is not None and why is None:
        # The item is already off the list: whatever stops the relay, the answer goes to the item's agent.
        interrupted: BaseException | None = None
        try:
            _sync_herdr_pane_compat(target.pane_id, open_count, target.herdr_session)
            why = _relay(target, target.route, single_choice)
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
                    f'The user picked "{single_choice}" on the {_item_head(target)}; '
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
            _sync_herdr_pane_compat(target.pane_id, open_count, target.herdr_session)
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
        _sync_herdr_pane_compat(target.pane_id, open_count, target.herdr_session)
        if target.route is None:
            with _locked_state() as (path, state):
                state.pending_answers.append(_pending_answer(target, message, time.time(), cleaned_images))
                _save_unlocked(path, state)

    return target, message, "queued"


def drain_pending_answers(
    *,
    conversation_id: str | None = None,
    pane_id: str | None = None,
    herdr_session: str | None = None,
) -> list[PendingAnswer]:
    """Pop all pending answers matching conversation_id or pane_id."""
    if conversation_id is None and pane_id is None:
        return []
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    drained: list[PendingAnswer] = []
    with _locked_state() as (path, state):
        kept: list[PendingAnswer] = []
        for ans in state.pending_answers:
            matches = (
                (conversation_id is not None and ans.conversation_id == conversation_id)
                or (
                    ans.conversation_id is None
                    and _same_pane(ans.pane_id, ans.herdr_session, pane_id, resolved_session)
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
            herdr_session=item.herdr_session,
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
        state.draft_choices.pop(removed.id, None)
        _queue_notice(state, removed, f"The user dismissed without answering on the {_item_head(removed)}", now)
        if removed.pane_id is not None:
            open_count = count_for_pane(
                state.items,
                removed.pane_id,
                herdr_session=removed.herdr_session,
            )
            _update_synced_count(
                state.pane_sessions,
                removed.pane_id,
                removed.herdr_session,
                open_count,
            )
        _save_unlocked(path, state)
    _sync_herdr_pane_compat(removed.pane_id, open_count, removed.herdr_session)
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
            state.draft_choices.pop(item.id, None)
            removed = True
            text = f"Watch exited with code {exit_code}; the item left the {_item_head(item)}"
        else:
            ended = replace(item, watch_state=WATCH_EXITED, watch_exit_code=exit_code)
            state.items[index] = ended
            text = f"Watch exited with code {exit_code}; the item stays on the {_item_head(item)}"
        _queue_notice(state, item, text, now)
        open_count = (
            count_for_pane(state.items, item.pane_id, herdr_session=item.herdr_session)
            if item.pane_id is not None
            else 0
        )
        if removed:
            _update_synced_count(state.pane_sessions, item.pane_id, item.herdr_session, open_count)
        _save_unlocked(path, state)
    if removed:
        _sync_herdr_pane_compat(item.pane_id, open_count, item.herdr_session)
    return ended


def drain_notices(
    *,
    conversation_id: str | None = None,
    pane_id: str | None = None,
    herdr_session: str | None = None,
) -> list[PendingNotice]:
    """Pop the notices for conversation_id, or for pane_id when a notice has no conversation."""
    if conversation_id is None and pane_id is None:
        return []
    resolved_session = clean_text(herdr_session) or current_herdr_session()
    with _locked_state() as (path, state):
        changed = _stop_orphaned_watches(state, time.time())
        drained: list[PendingNotice] = []
        kept: list[PendingNotice] = []
        for notice in state.pending_notices:
            matches = (conversation_id is not None and notice.conversation_id == conversation_id) or (
                notice.conversation_id is None
                and _same_pane(notice.pane_id, notice.herdr_session, pane_id, resolved_session)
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
    resolved_session = current_herdr_session()
    # Herdr sets HERDR_ACTIVE_PANE_ID to the pane that was focused before spawning a
    # keys.command binding (e.g. type = "pane" or type = "popup"). Prefer it over
    # `herdr pane current`, which points at the temporary overlay pane itself.
    active_pane = clean_text(os.environ.get("HERDR_ACTIVE_PANE_ID"))
    if active_pane is not None:
        return active_pane, _herdr_pane_conversation_id(active_pane, herdr_session=resolved_session)

    herdr = _herdr_bin()
    if herdr is None:
        return clean_text(os.environ.get("HERDR_PANE_ID")), clean_text(
            os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
        )
    proc = _run_herdr([herdr, *_herdr_session_args(resolved_session), "pane", "current"])
    if proc is None or proc.returncode != 0:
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
