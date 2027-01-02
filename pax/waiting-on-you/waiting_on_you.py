"""Non-blocking actions and questions for the user: agent tools, status-bar summary, /woy command, and herdr pane TUI."""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import sys
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, Required, TypedDict

from pydantic_ai import RunContext
from pydantic_ai.capabilities import AbstractCapability, AgentCapability
from pydantic_ai.messages import BinaryContent
from pydantic_ai.toolsets import AbstractToolset, FunctionToolset
from pydantic_ai_pax.commands import Command
from pydantic_ai_pax.plugins import (
    ConversationChanged,
    ConversationDeleted,
    NoSettings,
    Plugin,
    PluginHost,
    SessionEnd,
    SessionStart,
    TurnEnd,
)
from pydantic_ai_pax.ui.rendering.status import StatusSegment

if TYPE_CHECKING:
    from pydantic_ai.models import ModelRequestContext

_LOGGER = logging.getLogger(__name__)
_POLL_INTERVAL_SECONDS = 0.3

_RULE = (
    "# Asking the user without blocking\n\n"
    "When you need something from the user and the answer does not block your next step, "
    "call `waiting_on_you_add` and keep working.\n"
    "Use it for an action the user must take, a choice, or a value.\n"
    "The answer reaches you later as a user message from the waiting-on-you plugin.\n"
    "Use `ask_user` only when you cannot continue without the answer.\n"
    "Never ask for a secret through `waiting_on_you_add`: answers land in the conversation transcript.\n"
    "Call `waiting_on_you_resolve` if you see the item done first, or it stops mattering.\n"
    "Before calling `waiting_on_you_add` for an ask that a peer agent may already have raised, "
    "call `waiting_on_you_list(all=True)` to inspect open items across sessions, "
    "so the user does not receive duplicate items.\n"
    "When `waiting_on_you_add` rejects a likely duplicate of an open item, skip adding if the existing item "
    "covers the ask, or pass `allow_duplicate=True` if the ask is distinct.\n"
    "When coordinating peer agents on a single-select choice, keep one coordinator-owned item with `route` "
    "(or leave the peer's existing open item in place) instead of opening a duplicate item.\n"
    "When detail carries Markdown formatting (headings, lists, code), pass `markdown=True` so the pane renders it.\n"
    "When a command can wait for the item to be done, such as `gh pr checks 42 --watch`, "
    "run it with `shell` in background mode and pass the `Status:` path it prints to `waiting_on_you_add` "
    "as `watch` with `dismiss_on: [0]`, so a failed check leaves the item open, "
    "instead of checking and calling `waiting_on_you_resolve` yourself.\n"
    "This rule holds over any instruction that sends every question to `ask_user`."
)


class _RouteArgs(TypedDict, total=False):
    agent: Required[str]
    ref: Required[str]
    followups: dict[str, str]


class _Route(Protocol):
    @property
    def agent(self) -> str: ...


class _WaitingItem(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def title(self) -> str: ...
    @property
    def detail(self) -> str | None: ...
    @property
    def unblocks(self) -> str | None: ...
    @property
    def options(self) -> tuple[str, ...] | None: ...
    @property
    def multi_select(self) -> bool: ...
    @property
    def text_answer(self) -> bool: ...
    @property
    def markdown(self) -> bool: ...
    @property
    def created_at(self) -> float: ...
    @property
    def pane_id(self) -> str | None: ...
    @property
    def conversation_id(self) -> str | None: ...
    @property
    def watch(self) -> str | None: ...
    @property
    def watch_state(self) -> str | None: ...


class _PendingAnswer(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def text(self) -> str: ...
    @property
    def images(self) -> tuple[str, ...]: ...


class _PendingNotice(Protocol):
    @property
    def text(self) -> str: ...


class _WatchEnd(Protocol):
    @property
    def exit_code(self) -> int | None: ...


class _WatchPoller(Protocol):
    @property
    def owner_id(self) -> str: ...
    def start(self) -> None: ...
    def close(self, timeout: float = 5.0) -> None: ...


class _OpenItemEntry(Protocol):
    @property
    def item(self) -> _WaitingItem: ...
    @property
    def harness(self) -> str | None: ...


class _DuplicateMatch(Protocol):
    @property
    def item(self) -> _WaitingItem: ...
    @property
    def reasons(self) -> tuple[str, ...]: ...
    @property
    def harness(self) -> str | None: ...


class _StoreModule(Protocol):
    TITLE: str
    ROUTE_ERROR: str
    ROUTE_MULTI_SELECT_ERROR: str
    DuplicateItemError: type[Exception]
    WatchEnd: Callable[..., _WatchEnd]
    WatchPoller: Callable[[Callable[[_WaitingItem], _WatchEnd | None]], _WatchPoller]

    def clean_text(self, value: object) -> str | None: ...
    def clean_texts(self, value: object) -> tuple[str, ...] | None: ...
    def clean_exit_codes(self, value: object) -> tuple[int, ...] | None: ...
    def clean_route(
        self,
        value: object,
        options: tuple[str, ...] | None,
        *,
        multi_select: bool = False,
    ) -> _Route | None: ...
    def current_herdr_session(self) -> str | None: ...
    def watch_status_line(self, item: _WaitingItem) -> str | None: ...
    def created_line(self, item: _WaitingItem) -> str | None: ...
    def state_file_path(self) -> Path: ...
    def record_pane_session(
        self,
        pane_id: str | None,
        conversation_id: str | None,
        cwd: str | None,
    ) -> int: ...
    def add_item(
        self,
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
        route: _Route | None = None,
        *,
        check_duplicates: bool = False,
    ) -> _WaitingItem: ...
    def resolve_item(
        self,
        item_id: str,
        *,
        conversation_id: str | None = None,
        pane_id: str | None = None,
        herdr_session: str | None = None,
    ) -> _WaitingItem | None: ...
    def resolve_conversation_items(self, conversation_id: str) -> int: ...
    def list_items(
        self,
        *,
        pane_id: str | None = None,
        conversation_id: str | None = None,
        all_panes: bool = False,
    ) -> list[_WaitingItem]: ...
    def list_all_open_entries(self) -> list[_OpenItemEntry]: ...
    def find_open_entry(self, item_id: str) -> _OpenItemEntry | None: ...
    def live_agent_labels(
        self,
    ) -> tuple[dict[str, tuple[str | None, str | None]], dict[str, tuple[str | None, str | None]]]: ...
    def format_owner_tag(
        self,
        item: _WaitingItem,
        *,
        harness: str | None = None,
        current_conversation_id: str | None = None,
        current_pane_id: str | None = None,
        current_herdr_session: str | None = None,
        agent_labels: tuple[dict[str, tuple[str | None, str | None]], dict[str, tuple[str | None, str | None]]]
        | None = None,
    ) -> str: ...
    def format_all_items_list(
        self,
        entries: Sequence[_OpenItemEntry],
        *,
        current_conversation_id: str | None = None,
        current_pane_id: str | None = None,
        current_herdr_session: str | None = None,
    ) -> str: ...
    def format_duplicate_warning(
        self,
        matches: Sequence[_DuplicateMatch],
        *,
        current_conversation_id: str | None = None,
        current_pane_id: str | None = None,
        current_herdr_session: str | None = None,
        list_hint: str = ...,
        override_hint: str = ...,
    ) -> str: ...
    def answer_item(
        self,
        item_id: str,
        *,
        choice: str | None = None,
        choices: Sequence[str] = (),
        note: str | None = None,
        note_alone: bool = False,
        images: tuple[str, ...] = (),
    ) -> tuple[_WaitingItem, str, str]: ...
    def drain_pending_answers(
        self,
        *,
        conversation_id: str | None = None,
        pane_id: str | None = None,
    ) -> list[_PendingAnswer]: ...
    def drain_notices(
        self,
        *,
        conversation_id: str | None = None,
        pane_id: str | None = None,
    ) -> list[_PendingNotice]: ...


def _load_store() -> _StoreModule:
    override = os.environ.get("WAITING_ON_YOU_STORE_PATH", "").strip()
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override).expanduser())
    here = Path(__file__).resolve()
    if len(here.parents) >= 3:
        candidates.append(here.parents[2] / "antigravity" / "waiting-on-you" / "scripts" / "store.py")
    candidates.append(Path.home() / ".gemini" / "config" / "plugins" / "waiting-on-you" / "scripts" / "store.py")

    store_path = next((p for p in candidates if p.is_file()), None)
    if store_path is None:
        raise ImportError(
            "waiting-on-you store.py not found; symlink waiting_on_you.py from davids-ai-toolset "
            "or install antigravity/waiting-on-you."
        )
    mod_name = "_waiting_on_you_shared_store"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file is not None and Path(existing_file).resolve() == store_path.resolve():
            return existing  # type: ignore[return-value]
    spec = importlib.util.spec_from_file_location(mod_name, store_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load waiting-on-you store from {store_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module  # type: ignore[return-value]


_STORE = _load_store()


def _read_job_status(path: Path) -> tuple[int, int | None] | None:
    """`(pid, exit_code)` from the `status.json` of a harness shell job, or None when the file is not one.

    The job's wrapper writes `{"pid": ..., "exit_code": null}` before the command runs, and the exit code once it
    ends; it records 143 when the job is stopped with SIGTERM, and nothing when it is killed with SIGKILL.
    """
    try:
        raw: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    pid = raw.get("pid")
    exit_code = raw.get("exit_code")
    if isinstance(pid, bool) or not isinstance(pid, int):
        return None
    if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
        return None
    return pid, exit_code


def _process_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _shell_job_end(item: _WaitingItem) -> _WatchEnd | None:
    """How the background shell job whose status file `item.watch` names ended, or None while it runs."""
    if item.watch is None:
        return _STORE.WatchEnd(exit_code=None)
    path = Path(item.watch)
    status = _read_job_status(path)
    if status is not None and status[1] is None and not _process_alive(status[0]):
        # The wrapper is gone: it published its exit code just before exiting, or was killed before it could.
        status = _read_job_status(path)
        if status is not None and status[1] is None:
            return _STORE.WatchEnd(exit_code=None)
    if status is None:
        return _STORE.WatchEnd(exit_code=None)
    return None if status[1] is None else _STORE.WatchEnd(exit_code=status[1])


def _load_images(paths: Sequence[str]) -> list[BinaryContent]:
    loaded: list[BinaryContent] = []
    for raw in paths:
        path = Path(raw)
        if not path.is_file():
            continue
        try:
            loaded.append(BinaryContent.from_path(path))
        except (OSError, ValueError):
            _LOGGER.debug("Could not attach image %s to waiting-on-you reply", path, exc_info=True)
    return loaded


class _WaitingOnYouCapability(AbstractCapability[None]):
    """Exposes waiting-on-you tools, instructions, and notices on the main conversation only."""

    def __init__(
        self,
        *,
        toolset: FunctionToolset[None],
        conversation_id: Callable[[], str],
        drain_notices: Callable[[], Sequence[str]],
        active: bool = True,
    ) -> None:
        self._toolset = toolset
        self._conversation_id = conversation_id
        self._drain_notices = drain_notices
        self._active = active

    def get_toolset(self) -> AbstractToolset[None] | None:
        return self._toolset if self._active else None

    def get_instructions(self) -> str | None:
        return _RULE if self._active else None

    async def for_run(self, ctx: RunContext[None]) -> AbstractCapability[None]:
        if ctx.conversation_id != self._conversation_id():
            return _WaitingOnYouCapability(
                toolset=self._toolset,
                conversation_id=self._conversation_id,
                drain_notices=self._drain_notices,
                active=False,
            )
        return self

    async def before_model_request(
        self,
        ctx: RunContext[None],
        request_context: ModelRequestContext,
    ) -> ModelRequestContext:
        """Add the notices queued since the last request, such as how a watch ended, to the request being sent.

        Notices ride along with a request the session makes anyway: delivering one never starts a turn.
        """
        if self._active:
            for text in self._drain_notices():
                ctx.enqueue(text)
        return request_context


class WaitingOnYouPlugin(Plugin[NoSettings, None]):
    """Non-blocking user asks for Pax: tools, status-bar indicator, /woy command, and shared herdr pane TUI."""

    def __init__(self, host: PluginHost[None], settings: NoSettings) -> None:
        super().__init__(host, settings)
        self._cached_items: list[_WaitingItem] = []
        self._last_stat: tuple[int, int] | None = None
        self._stop: asyncio.Event | None = None
        self._watcher: asyncio.Task[None] | None = None
        self._watch_poller: _WatchPoller | None = None
        self._toolset = self._build_toolset()
        self._capability = _WaitingOnYouCapability(
            toolset=self._toolset,
            conversation_id=lambda: self.host.conversation.conversation_id,
            drain_notices=self._drain_notices,
        )

    def _pane_id(self) -> str | None:
        if not self.host.console.is_terminal:
            return None
        return _STORE.clean_text(os.environ.get("HERDR_PANE_ID"))

    def _conversation_id(self) -> str:
        return self.host.conversation.conversation_id

    def _drain_notices(self) -> list[str]:
        notices = _STORE.drain_notices(conversation_id=self._conversation_id(), pane_id=self._pane_id())
        return [notice.text for notice in notices]

    def _build_toolset(self) -> FunctionToolset[None]:
        toolset: FunctionToolset[None] = FunctionToolset()

        def waiting_on_you_add(
            title: str,
            detail: str | None = None,
            unblocks: str | None = None,
            options: list[str] | None = None,
            multi_select: bool = False,
            text_answer: bool = False,
            markdown: bool = False,
            watch: str | None = None,
            dismiss_on: list[int] | None = None,
            route: _RouteArgs | None = None,
            allow_duplicate: bool = False,
        ) -> str:
            """Put an action or question for the user on the "Waiting on you" list, then keep working.

            Use for anything you need from the user that does not block your next step: run a command,
            approve or merge something, plug in a device, pick between options, or give a value.
            Never ask for a secret: the answer lands in the transcript.
            Checks open items across all sessions for likely duplicates and rejects matches unless
            `allow_duplicate=True`.
            With watch, the item clears itself when that background command ends. With route, a pressed option
            with no note goes straight to the agent the route names. With `markdown=True`, detail renders
            as Markdown in the pane. A message on your next turn tells you how a
            watch ended, that the user dismissed an item without answering, or that an answer went through its route.

            Args:
                title: The action or question, one line. Example: "Plug in the SD card".
                detail: What the user needs to do it: exact command, link, or path.
                unblocks: What you will do once it is answered.
                options: Choices the user picks one of (or multiple when multi_select is True).
                multi_select: Allow the user to pick multiple options before submitting. Ignored without options.
                text_answer: The answer is a typed value (no done button). Ignored when options are given.
                markdown: Detail is Markdown to render in the pane (headings, lists, code, tables, links).
                    Omit, and detail shows exactly as written.
                watch: The `Status:` path the shell tool printed for a background command that ends once the
                    item is done, such as `gh pr checks 42 --watch`.
                dismiss_on: The exit codes of the watched command that clear the item. Omit to clear on any exit.
                    Another exit code leaves the item open, marked with that code; a killed command leaves it
                    open, marked stopped.
                route: Where a pressed option goes without you: the herdr agent that asked (`agent`), its own
                    text for the ask (`ref`), and optionally, per option, the instruction it gets with that answer
                    (`followups`). Needs options. Leave it out when the answer needs your judgment.
                allow_duplicate: Set True to add the item even when an open item in this or another session
                    looks like a duplicate.
            """
            cleaned_options = _STORE.clean_texts(options) if options is not None else None
            resolved_multi_select = cleaned_options is not None and multi_select
            status_path: Path | None = None
            if (cleaned_watch := _STORE.clean_text(watch)) is not None:
                status_path = Path(cleaned_watch).expanduser()
                if not status_path.is_absolute():
                    status_path = Path(self.host.workspace) / status_path
                if _read_job_status(status_path) is None:
                    return (
                        "Not added: watch must be the Status path the shell tool printed for a background command, "
                        "ending in status.json."
                    )
            codes = _STORE.clean_exit_codes(dismiss_on)
            if dismiss_on is not None and codes is None:
                return "Not added: dismiss_on must be a non-empty list of exit codes 0-255."
            if codes is not None and status_path is None:
                return "Not added: dismiss_on needs watch."
            if route is not None and resolved_multi_select:
                return f"Not added: {_STORE.ROUTE_MULTI_SELECT_ERROR}."
            cleaned_route = _STORE.clean_route(route, cleaned_options, multi_select=resolved_multi_select)
            if route is not None and cleaned_route is None:
                return f"Not added: {_STORE.ROUTE_ERROR}."
            poller = self._ensure_watch_poller() if status_path is not None else None
            try:
                item = _STORE.add_item(
                    title=title,
                    detail=detail,
                    unblocks=unblocks,
                    options=cleaned_options,
                    multi_select=resolved_multi_select,
                    text_answer=(cleaned_options is None and text_answer),
                    markdown=markdown,
                    pane_id=self._pane_id(),
                    conversation_id=self._conversation_id(),
                    cwd=str(self.host.workspace),
                    watch=str(status_path) if status_path is not None else None,
                    dismiss_on=codes,
                    watch_owner=poller.owner_id if poller is not None else None,
                    route=cleaned_route,
                    check_duplicates=not allow_duplicate,
                )
            except _STORE.DuplicateItemError as dup:
                matches = getattr(dup, "matches", ())
                return _STORE.format_duplicate_warning(
                    matches,
                    current_conversation_id=self._conversation_id(),
                    current_pane_id=self._pane_id(),
                    current_herdr_session=_STORE.current_herdr_session(),
                    list_hint="waiting_on_you_list(all=True)",
                    override_hint="waiting_on_you_add(..., allow_duplicate=True)",
                )
            self._refresh_cache()
            if poller is not None:
                poller.start()
                return (
                    f"Added as {item.id}, watching its command. "
                    "Keep working; a message will tell you when the user answers it or the command ends."
                )
            return f"Added as {item.id}. Keep working; a message will tell you when the user answers it."

        def waiting_on_you_resolve(id: str) -> str:
            """Take an item off the "Waiting on you" list because it is already done or no longer matters.

            Not needed after the user answers it. Only removes items owned by this session.

            Args:
                id: The id returned by waiting_on_you_add.
            """
            conv_id = self._conversation_id()
            pane_id = self._pane_id()
            herdr_sess = _STORE.current_herdr_session()
            removed = _STORE.resolve_item(
                id,
                conversation_id=conv_id,
                pane_id=pane_id,
                herdr_session=herdr_sess,
            )
            self._refresh_cache()
            if removed is None:
                existing = _STORE.find_open_entry(id)
                if existing is not None:
                    owner = _STORE.format_owner_tag(
                        existing.item,
                        harness=existing.harness,
                        current_conversation_id=conv_id,
                        current_pane_id=pane_id,
                        current_herdr_session=herdr_sess,
                        agent_labels=_STORE.live_agent_labels(),
                    )
                    return (
                        f"Item {id} belongs to another session ({owner}); "
                        "waiting_on_you_resolve only removes items owned by this session."
                    )
                return f"no item {id} on the pane"
            return f"Removed {removed.id}."

        def waiting_on_you_list(all: bool = False) -> str:
            """List currently open items on the "Waiting on you" list.

            By default returns only this session's open items; pass `all=True` to list open items across
            all sessions in the shared store, tagged with owning session, agent, and pane.

            Args:
                all: When True, list open items across all sessions in the shared store with owner metadata.
                    Defaults to False (this session only).
            """
            if all:
                return _STORE.format_all_items_list(
                    _STORE.list_all_open_entries(),
                    current_conversation_id=self._conversation_id(),
                    current_pane_id=self._pane_id(),
                    current_herdr_session=_STORE.current_herdr_session(),
                )
            items = self._refresh_cache()
            if not items:
                return "Nothing waiting on you."
            lines: list[str] = []
            for item in items:
                watch_line = _STORE.watch_status_line(item)
                lines.append(f"- [{item.id}] {item.title}" + (f" ({watch_line})" if watch_line else ""))
            return "\n".join(lines)

        toolset.add_function(waiting_on_you_add)
        toolset.add_function(waiting_on_you_resolve)
        toolset.add_function(waiting_on_you_list)
        return toolset

    def _ensure_watch_poller(self) -> _WatchPoller:
        if self._watch_poller is None:
            self._watch_poller = _STORE.WatchPoller(_shell_job_end)
        return self._watch_poller

    def _state_signature(self) -> tuple[int, int] | None:
        try:
            st = _STORE.state_file_path().stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _refresh_cache(self) -> list[_WaitingItem]:
        items = _STORE.list_items(
            pane_id=self._pane_id(),
            conversation_id=self._conversation_id(),
        )
        self._cached_items = items
        self._last_stat = self._state_signature()
        return items

    def _deliver_pending(self) -> int:
        if not self.host.can_wake:
            return 0
        answers = _STORE.drain_pending_answers(
            conversation_id=self._conversation_id(),
            pane_id=self._pane_id(),
        )
        delivered = 0
        for ans in answers:
            images = _load_images(ans.images)
            try:
                self.host.send_input(ans.text, images=images)
                delivered += 1
            except ValueError:
                # For example, attached images exceeded Pax's 32 MiB queue limit; fall back to text paths.
                try:
                    self.host.send_input(ans.text)
                    delivered += 1
                except RuntimeError:
                    _LOGGER.debug("Cannot deliver waiting-on-you answer %s: no prompt", ans.id)
            except RuntimeError:
                _LOGGER.debug("Cannot deliver waiting-on-you answer %s: no prompt", ans.id)
        if delivered:
            self._refresh_cache()
        return delivered

    def _sync_from_disk(self, *, force: bool = False) -> None:
        sig = self._state_signature()
        if not force and sig == self._last_stat:
            return
        self._refresh_cache()
        self._deliver_pending()

    def get_capabilities(self) -> Sequence[AgentCapability[None]]:
        if not self.host.can_wake:
            return ()
        return (self._capability,)

    def get_commands(self) -> Sequence[Command]:
        return (
            Command(
                name="woy",
                description="Inspect or answer waiting-on-you items (/woy [list|answer <id> ...|resolve <id>])",
                handler=self._woy_command,
                during_turn=True,
                args_during_turn=True,
            ),
        )

    def get_status_segments(self) -> Sequence[StatusSegment]:
        return (self._status_segment,)

    def _status_segment(self) -> str:
        items = self._cached_items
        if not items:
            return ""
        title = items[0].title
        if len(title) > 48:
            title = title[:45] + "..."
        hint = _STORE.clean_text(os.environ.get("WAITING_ON_YOU_SHORTCUT")) or (
            "prefix+y" if self._pane_id() is not None else "/woy"
        )
        return f"{len(items)} waiting on you: {title} ({hint})"

    def _woy_command(self, args: list[str]) -> str | Awaitable[str]:
        if not args or args[0] == "list":
            if len(args) >= 2 and "--all" in args[1:]:
                return _STORE.format_all_items_list(
                    _STORE.list_all_open_entries(),
                    current_conversation_id=self._conversation_id(),
                    current_pane_id=self._pane_id(),
                    current_herdr_session=_STORE.current_herdr_session(),
                )
            items = self._refresh_cache()
            if not items:
                return "Nothing waiting on you."
            lines: list[str] = []
            for item in items:
                created = _STORE.created_line(item)
                lines.append(f"{created + ' ' if created else ''}[{item.id}] {item.title}")
                if item.detail:
                    lines.append(f"    {item.detail}")
                if item.options:
                    opt_label = "options (multi)" if item.multi_select else "options"
                    lines.append(f"    {opt_label}: {', '.join(item.options)}")
                watch_line = _STORE.watch_status_line(item)
                if watch_line is not None:
                    lines.append(f"    {watch_line}")
            return "\n".join(lines)

        sub = args[0]
        if sub == "resolve" and len(args) == 2:
            removed = _STORE.resolve_item(args[1])
            self._refresh_cache()
            if removed is None:
                raise ValueError(f"No item {args[1]!r}.")
            return f"Resolved [{removed.id}]."

        if sub == "answer" and len(args) >= 2:
            item_id = args[1]
            choices: list[str] = []
            note_parts: list[str] = []
            image_paths: list[str] = []
            note_alone = False
            i = 2
            while i < len(args):
                tok = args[i]
                if tok == "--choice" and i + 1 < len(args):
                    choices.append(args[i + 1])
                    i += 2
                elif tok == "--note" and i + 1 < len(args):
                    note_parts.append(args[i + 1])
                    i += 2
                elif tok == "--image" and i + 1 < len(args):
                    image_paths.append(args[i + 1])
                    i += 2
                elif tok == "--reply":
                    note_alone = True
                    i += 1
                else:
                    note_parts.append(tok)
                    i += 1
            note = " ".join(note_parts).strip() or None
            return self._answer(
                item_id,
                choices=tuple(choices),
                note=note,
                note_alone=note_alone,
                images=tuple(image_paths),
            )

        raise ValueError("Usage: /woy [list | answer <id> [--choice C] [--note N] [--image PATH] [--reply] | resolve <id>]")

    async def _answer(
        self,
        item_id: str,
        *,
        choices: tuple[str, ...],
        note: str | None,
        note_alone: bool,
        images: tuple[str, ...],
    ) -> str:
        """Answer off the event loop: a routed answer waits on woy-relay for up to a minute."""
        try:
            answered, _, _ = await asyncio.to_thread(
                _STORE.answer_item, item_id, choices=choices, note=note, note_alone=note_alone, images=images
            )
        except (KeyError, ValueError) as exc:
            raise ValueError(str(exc)) from exc
        self._refresh_cache()
        self._deliver_pending()
        return f"Answered [{answered.id}]."

    async def on_session_start(self, event: SessionStart) -> None:
        _STORE.record_pane_session(self._pane_id(), self._conversation_id(), str(self.host.workspace))
        self._sync_from_disk(force=True)
        if self._watcher is not None or not self.host.can_wake:
            return
        stop = asyncio.Event()
        self._stop = stop

        async def _watch() -> None:
            while not stop.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=_POLL_INTERVAL_SECONDS)
                if stop.is_set():
                    break
                self._sync_from_disk()

        self._watcher = asyncio.create_task(_watch(), name="pax-waiting-on-you")

    async def on_turn_end(self, event: TurnEnd) -> None:
        self._sync_from_disk(force=True)

    async def on_conversation_changed(self, event: ConversationChanged) -> None:
        _STORE.record_pane_session(self._pane_id(), event.conversation_id, str(self.host.workspace))
        self._sync_from_disk(force=True)

    async def on_conversation_deleted(self, event: ConversationDeleted) -> None:
        _STORE.resolve_conversation_items(event.conversation_id)
        self._refresh_cache()

    async def on_session_end(self, event: SessionEnd) -> None:
        # Nothing polls this session's watches once it ends: their items stay open, marked stopped.
        poller, self._watch_poller = self._watch_poller, None
        if poller is not None:
            await asyncio.to_thread(poller.close)
        watcher, self._watcher = self._watcher, None
        stop, self._stop = self._stop, None
        if stop is not None:
            stop.set()
        if watcher is not None:
            try:
                await asyncio.wait((watcher,))
            except asyncio.CancelledError:
                watcher.cancel()
                await asyncio.wait((watcher,))
                raise
            if not watcher.cancelled():
                watcher.result()
