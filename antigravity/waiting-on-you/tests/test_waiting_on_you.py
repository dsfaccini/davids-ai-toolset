#!/usr/bin/env python3
"""Unit and integration tests for Antigravity waiting-on-you plugin."""

from __future__ import annotations

import contextlib
import curses
import fcntl
import io
import json
import os
import pty
import select
import stat
import struct
import subprocess
import sys
import tempfile
import termios
import time
import unittest
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import agy_tasks  # noqa: E402
import hook  # noqa: E402
import mcp_server  # noqa: E402
import popup  # noqa: E402
import statusline  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "herdr-plugin"))
import click  # noqa: E402
import store  # noqa: E402


class _FakeWindow:
    def __init__(
        self,
        events: list[int | Callable[[], int]],
        wch_events: list[str | int | None] | None = None,
    ) -> None:
        self._events = list(events)
        self._wch_events = list(wch_events or [])
        self.getch_calls = 0
        self.texts: list[str] = []
        self.delay = -1

    def timeout(self, delay: int) -> None:
        self.delay = delay

    def erase(self) -> None:
        pass

    def getmaxyx(self) -> tuple[int, int]:
        return (24, 80)

    def move(self, y: int, x: int) -> None:
        self._y, self._x = y, x

    def addstr(self, text: str, _attr: int = 0) -> None:
        self.texts.append(text)
        self._x += len(text)

    def getyx(self) -> tuple[int, int]:
        return (getattr(self, "_y", 0), getattr(self, "_x", 0))

    def clrtoeol(self) -> None:
        pass

    def attron(self, _attr: int) -> None:
        pass

    def attroff(self, _attr: int) -> None:
        pass

    def addnstr(self, _y: int, _x: int, text: str, _n: int, _attr: int = 0) -> None:
        self.texts.append(text)

    def refresh(self) -> None:
        pass

    def getch(self) -> int:
        self.getch_calls += 1
        if not self._events:
            raise AssertionError("TUI requested input after it should have exited")
        event = self._events.pop(0)
        return event() if callable(event) else event

    def get_wch(self) -> str | int:
        event = self._wch_events.pop(0) if self._wch_events else None
        if event is not None:
            return event
        # A None event is a pause: a read with a timeout gets no key, a blocking read waits it out.
        if self.delay >= 0:
            raise curses.error("no input")
        if self._wch_events:
            return self.get_wch()
        raise AssertionError("TUI prompt requested key after wch_events exhausted")


class WaitingOnYouTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.state_file = self.tmp / "state.json"
        self.old_env = dict(os.environ)
        os.environ["WAITING_ON_YOU_STATE_FILE"] = str(self.state_file)
        os.environ["WAITING_ON_YOU_SKIP_HERDR"] = "1"
        os.environ["HERDR_PANE_ID"] = "w1:p1"
        for var in (
            "ANTIGRAVITY_CONVERSATION_ID",
            "HERDR_SESSION",
            "HERDR_SOCKET_PATH",
            "HERDR_ACTIVE_PANE_ID",
            "HERDR_MANAGER_SESSION",
        ):
            os.environ.pop(var, None)
        self.brain = self.tmp / "brain"
        os.environ["WAITING_ON_YOU_AGY_BRAIN_DIR"] = str(self.brain)
        self.pollers: list[store.WatchPoller] = []

    def tearDown(self) -> None:
        for poller in self.pollers:
            poller.close()
        mcp_server.close_watch_poller()
        os.environ.clear()
        os.environ.update(self.old_env)
        self.tmpdir.cleanup()

    def test_add_list_resolve_lifecycle(self) -> None:
        item = store.add_item(
            title="Approve PR #42",
            detail="gh pr review 42 --approve",
            unblocks="merge and release",
            options=("Approved", "Hold"),
            conversation_id="conv-1",
        )
        self.assertEqual(len(item.id), 6)
        self.assertEqual(item.options, ("Approved", "Hold"))
        self.assertFalse(item.text_answer)

        listed = store.list_items(conversation_id="conv-1")
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].id, item.id)

        removed = store.resolve_item(item.id)
        self.assertIsNotNone(removed)
        self.assertEqual(store.list_items(conversation_id="conv-1"), [])
        self.assertIsNone(store.resolve_item(item.id))

    def test_markdown_flag_round_trips_and_defaults_off(self) -> None:
        plain = store.add_item(title="Plain", detail="run make now", conversation_id="conv-1")
        rich = store.add_item(title="Rich", detail="# Plan\n\n- one", conversation_id="conv-1", markdown=True)
        self.assertFalse(plain.markdown)
        self.assertTrue(rich.markdown)
        listed = {item.title: item.markdown for item in store.list_items(conversation_id="conv-1")}
        self.assertEqual(listed, {"Plain": False, "Rich": True})
        raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        by_title = {entry["title"]: entry for entry in raw["items"]}
        self.assertNotIn("markdown", by_title["Plain"])
        self.assertIs(by_title["Rich"]["markdown"], True)
        legacy = store.WaitingItem.from_dict({"id": "abc123", "title": "Old"})
        self.assertIsNotNone(legacy)
        assert legacy is not None
        self.assertFalse(legacy.markdown)

    def test_mcp_add_markdown_flag(self) -> None:
        self.assertNotIn("isError", mcp_server.handle_tool_call("add", {"title": "Doc", "detail": "# Hi", "markdown": True}))
        self.assertNotIn("isError", mcp_server.handle_tool_call("add", {"title": "Plain", "detail": "run make"}))
        by_title = {item.title: item.markdown for item in store.list_items(all_panes=True)}
        self.assertEqual(by_title, {"Doc": True, "Plain": False})

    def test_markdown_renderer_strips_markers_and_keeps_text(self) -> None:
        doc = (
            "# Title\n\nSome **bold** and `code` and [docs](https://example.com) here.\n\n"
            "- one\n- two\n\n| Name | Value |\n| --- | --- |\n| a | b |\n\n"
            "```\nraw *stars*\n```\n"
        )
        with mock.patch.object(curses, "color_pair", return_value=0):
            lines = popup._md_lines(doc, 40)
        text = "\n".join("".join(seg_text for seg_text, _attr in line) for line in lines)
        self.assertIn("Title", text)
        self.assertNotIn("# Title", text)
        self.assertIn("Some bold and code and docs (https://example.com) here.", " ".join(text.split()))
        self.assertIn("• one", text)
        self.assertIn("• two", text)
        self.assertIn("Name", text)
        self.assertIn("raw *stars*", text)
        self.assertNotIn("**", text)
        self.assertNotIn("```", text)

    def test_tui_renders_markdown_detail_and_scrolls_it(self) -> None:
        detail = "# Heading\n\n" + "\n\n".join(f"Paragraph {i} **b{i}**" for i in range(30))
        store.add_item(title="Doc", detail=detail, conversation_id="conv-1", markdown=True)
        win = self._run_fake_tui([curses.KEY_NPAGE, curses.KEY_NPAGE, curses.KEY_NPAGE, curses.KEY_NPAGE, ord("q")])
        joined = "\n".join(win.texts)
        self.assertIn("Heading", joined)
        self.assertNotIn("# Heading", joined)
        self.assertIn("Paragraph 29", " ".join(joined.split()))
        self.assertIn("[md]", joined)

    def test_draft_notes_persist_across_popup_sessions(self) -> None:
        item = store.add_item(title="Draft me", conversation_id="conv-draft")
        self._run_fake_tui([ord("n"), ord("q")], wch_events=[*"draft text", "\r"])
        self.assertEqual(store.load_drafts(), {item.id: (("draft text",), ())})

        win = self._run_fake_tui([ord("\n")])
        self.assertIn("draft text", "\n".join(win.texts))
        pending = store.drain_pending_answers(conversation_id="conv-draft")
        self.assertEqual(len(pending), 1)
        self.assertIn("Note: draft text", pending[0].text)
        self.assertEqual(store.load_drafts(), {})

    def test_draft_clears_when_the_item_leaves(self) -> None:
        item = store.add_item(title="Once", conversation_id="conv-draft2")
        store.save_draft(item.id, "keep", ("/tmp/a.png",))
        self.assertEqual(store.load_drafts(), {item.id: (("keep",), ("/tmp/a.png",))})
        store.resolve_item(item.id)
        self.assertEqual(store.load_drafts(), {})

        other = store.add_item(title="Twice", conversation_id="conv-draft2")
        store.save_draft(other.id, "bye")
        store.dismiss_item(other.id)
        self.assertEqual(store.load_drafts(), {})

    def test_draft_multinotes_persist_and_legacy_note_loads(self) -> None:
        item = store.add_item(title="Multi draft", conversation_id="conv-multi-draft")
        self._run_fake_tui(
            [ord("n"), ord("n"), ord("q")],
            wch_events=[*"first note", "\r", None, *"second note", "\r", None],
        )
        self.assertEqual(store.load_drafts(), {item.id: (("first note", "second note"), ())})

        win = self._run_fake_tui([ord("\n")])
        joined = "\n".join(win.texts)
        self.assertIn("[2 notes]", joined)
        self.assertIn("1. first note", joined)
        self.assertIn("2. second note", joined)
        [pending] = store.drain_pending_answers(conversation_id="conv-multi-draft")
        self.assertTrue(pending.text.endswith("Notes:\n- first note\n- second note"), pending.text)
        self.assertEqual(store.load_drafts(), {})

        legacy = store.add_item(title="Legacy", conversation_id="conv-multi-draft")
        raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        raw["drafts"] = {legacy.id: {"note": "from older version"}}
        self.state_file.write_text(json.dumps(raw), encoding="utf-8")
        self.assertEqual(store.load_drafts(), {legacy.id: (("from older version",), ())})

    def test_multinotes_formatting_overflow_and_route(self) -> None:
        action = store.add_item(title="Review plan", conversation_id="conv-mn")
        self.assertEqual(
            store.format_answer_message(action, notes=("first", "second")),
            f'The user marked done on the "Waiting on you" pane: Review plan [{action.id}]\nNotes:\n- first\n- second',
        )
        self.assertEqual(
            store.format_answer_message(action, notes=("line1\nline2", "second")),
            f'The user marked done on the "Waiting on you" pane: Review plan [{action.id}]\nNotes:\n- line1\n  line2\n- second',
        )

        choice_item = store.add_item(title="Pick", options=("a", "b"), conversation_id="conv-mn")
        self.assertEqual(
            store.format_answer_message(choice_item, choice="a", notes=("one", "two")),
            f'The user picked "a" on the "Waiting on you" pane: Pick [{choice_item.id}]\nNotes:\n- one\n- two',
        )

        text_item = store.add_item(title="Feedback", text_answer=True, conversation_id="conv-mn")
        self.assertEqual(
            store.format_answer_message(text_item, notes=("alpha", "beta")),
            f'The user replied on the "Waiting on you" pane: Feedback [{text_item.id}]\n- alpha\n- beta',
        )

        long_notes = ("a" * 2500, "b" * 2500)
        overflow = store.format_answer_message(action, notes=long_notes)
        self.assertIn("Notes: saved to ", overflow)
        saved_path = Path(overflow.splitlines()[1].removeprefix("Notes: saved to ").split(" ")[0])
        self.assertEqual(saved_path.read_text(encoding="utf-8"), f"- {'a' * 2500}\n- {'b' * 2500}\n")

        self._fake_relay()
        routed = self._routed("Ship?")
        _, message, mode = store.answer_item(routed.id, choice="yes", notes=("wait", "check logs"))
        self.assertEqual(mode, "queued")
        self.assertIn("Notes:\n- wait\n- check logs", message)
        self.assertTrue(message.endswith("Routed to gates-mgr, not relayed: the user added a note or an image."))

    def test_markdown_detection_signals(self) -> None:
        self.assertTrue(popup._md_looks_like("Run **make test** first"))
        self.assertTrue(popup._md_looks_like("# Plan\n\n- one"))
        self.assertTrue(popup._md_looks_like("see [docs](https://example.com)"))
        self.assertTrue(popup._md_looks_like("| a | b |\n| --- | --- |\n| 1 | 2 |"))
        self.assertFalse(popup._md_looks_like("run `make` *.log"))
        self.assertFalse(popup._md_looks_like("run **/*.log"))
        self.assertFalse(popup._md_looks_like("plain text, no marks"))

    def test_long_token_stays_whole_for_the_terminal_to_wrap(self) -> None:
        url = "https://example.com/" + "a" * 60
        with mock.patch.object(curses, "color_pair", return_value=0):
            lines = popup._md_lines(url, 30)
        self.assertEqual(len(lines), 1)
        self.assertEqual("".join(seg_text for seg_text, _attr in lines[0]), url)

    def test_tui_writes_a_long_url_as_one_segment(self) -> None:
        url = "https://dash.cloudflare.com/" + "a" * 90 + "?name=token"
        store.add_item(title="Link", detail=f"Create it: {url}", conversation_id="conv-link", markdown=True)
        win = self._run_fake_tui([ord("q")])
        self.assertIn(url, win.texts)

    def test_plain_markdown_looking_detail_renders_without_the_flag(self) -> None:
        store.add_item(title="Auto", detail="Run **make test** first, then `gh pr merge 42`", conversation_id="conv-auto")
        win = self._run_fake_tui([ord("q")])
        joined = " ".join("\n".join(win.texts).split())
        self.assertIn("Run make test first, then gh pr merge 42", joined)
        self.assertNotIn("**", joined)
        self.assertIn("[md]", "\n".join(win.texts))

        store.add_item(title="Cmd", detail="run `make` *.log **not bold", conversation_id="conv-auto")
        win = self._run_fake_tui([ord("j"), ord("q")])
        self.assertIn("run `make` *.log **not bold", "\n".join(win.texts))

    def _wake_fakes(
        self,
        agent: dict[str, object],
        send_exit: int = 0,
        send_err: str = "",
        screen: str | None = None,
    ) -> Path:
        fake_bin = self.tmp / "wake-bin"
        fake_bin.mkdir(exist_ok=True)
        agent_json = self.tmp / "agent.json"
        agent_json.write_text(json.dumps({"result": {"agent": agent}}), encoding="utf-8")
        screen_file = self.tmp / "agent-screen.txt"
        if screen is not None:
            screen_file.write_text(screen, encoding="utf-8")
        elif screen_file.exists():
            screen_file.unlink()
        herdr = fake_bin / "herdr"
        herdr.write_text(
            "#!/usr/bin/env bash\n"
            'if [[ "$1 $2" == "agent get" ]]; then cat "$FAKE_AGENT_JSON"; exit 0; fi\n'
            'if [[ "$1 $2" == "agent read" && -f "$FAKE_SCREEN_FILE" ]]; then cat "$FAKE_SCREEN_FILE"; exit 0; fi\n'
            "exit 0\n",
            encoding="utf-8",
        )
        sender = fake_bin / "herdr-send"
        sender.write_text(
            "#!/usr/bin/env bash\n"
            'printf "%s\\n" "$*" >> "$FAKE_SEND_LOG"\n'
            'if [[ -n "$FAKE_SEND_ERR" ]]; then echo "$FAKE_SEND_ERR" >&2; fi\n'
            'exit "${FAKE_SEND_EXIT:-0}"\n',
            encoding="utf-8",
        )
        herdr.chmod(0o755)
        sender.chmod(0o755)
        os.environ["HERDR_BIN_PATH"] = str(herdr)
        os.environ["FAKE_AGENT_JSON"] = str(agent_json)
        os.environ["FAKE_SCREEN_FILE"] = str(screen_file)
        os.environ["FAKE_SEND_LOG"] = str(self.tmp / "send.log")
        os.environ["FAKE_SEND_EXIT"] = str(send_exit)
        os.environ["FAKE_SEND_ERR"] = send_err
        os.environ["PATH"] = f"{fake_bin}:{os.environ.get('PATH', '')}"
        os.environ.pop("WAITING_ON_YOU_SKIP_HERDR", None)
        return self.tmp / "send.log"

    _AGY_EMPTY_SCREEN = (
        "Done.\n"
        + "─" * 40
        + "\n>\n"
        + "─" * 40
        + "\n? for shortcuts                          auto · Gemini Neon · high\n"
        + "  📁 ~/project  |  🤖 Gemini Neon (High)\n"
    )

    def test_idle_agy_agent_is_handed_the_answer(self) -> None:
        log = self._wake_fakes(
            {"agent": "agy", "agent_status": "idle", "pane_id": "w1:p1"},
            screen=self._AGY_EMPTY_SCREEN,
        )
        item = store.add_item(title="Plug in", conversation_id="conv-wake")
        _target, _message, mode = store.answer_item(item.id)
        self.assertEqual(mode, "sent")
        self.assertEqual(store.drain_pending_answers(conversation_id="conv-wake"), [])
        sent = log.read_text(encoding="utf-8")
        self.assertIn("--type", sent)
        self.assertIn("w1:p1", sent)
        self.assertIn("marked done", sent)

    def test_idle_or_done_agy_with_draft_keeps_the_queue(self) -> None:
        draft_screen = (
            "Done.\n"
            + "─" * 40
            + "\n> half-typed user draft\n"
            + "─" * 40
            + "\n                                         auto · Gemini Neon · high\n"
            + "  📁 ~/project  |  🤖 Gemini Neon (High)\n"
        )
        for status in ("idle", "done"):
            log = self._wake_fakes(
                {"agent": "agy", "agent_status": status, "pane_id": "w1:p1"},
                screen=draft_screen,
            )
            item = store.add_item(title=f"Draft {status}", conversation_id=f"conv-draft-{status}")
            _target, _message, mode = store.answer_item(item.id)
            self.assertEqual(mode, "queued")
            self.assertFalse(log.exists())
            self.assertEqual(len(store.drain_pending_answers(conversation_id=f"conv-draft-{status}")), 1)

        prose_rule_above_draft = (
            "─" * 40
            + "\n? for shortcuts\n"
            + "─" * 40
            + "\n> half-typed user draft\n"
            + "─" * 40
            + "\n                                         auto · Gemini Neon · high\n"
        )
        log_prose = self._wake_fakes(
            {"agent": "agy", "agent_status": "idle", "pane_id": "w1:p1"},
            screen=prose_rule_above_draft,
        )
        item_prose = store.add_item(title="Prose above draft", conversation_id="conv-prose-draft")
        _target, _message, mode_prose = store.answer_item(item_prose.id)
        self.assertEqual(mode_prose, "queued")
        self.assertFalse(log_prose.exists())

        # Unreadable / empty screen fails closed and queues rather than typing blindly.
        log_empty = self._wake_fakes({"agent": "agy", "agent_status": "idle", "pane_id": "w1:p1"})
        item_empty = store.add_item(title="No screen", conversation_id="conv-no-screen")
        _target, _message, mode_empty = store.answer_item(item_empty.id)
        self.assertEqual(mode_empty, "queued")
        self.assertFalse(log_empty.exists())

    def test_done_agent_is_handed_the_answer(self) -> None:
        # In herdr, `done` means an unfocused pane finished its turn and is still live at its prompt.
        log = self._wake_fakes(
            {"agent": "agy", "agent_status": "done", "pane_id": "w1:p1"},
            screen=self._AGY_EMPTY_SCREEN,
        )
        item = store.add_item(title="Approve deploy", conversation_id="conv-done-agy")
        _target, _message, mode = store.answer_item(item.id)
        self.assertEqual(mode, "sent")
        self.assertEqual(store.drain_pending_answers(conversation_id="conv-done-agy"), [])
        self.assertIn("--type", log.read_text(encoding="utf-8"))

        log.unlink()
        self._wake_fakes({"agent": "codex", "agent_status": "done", "pane_id": "w1:p1"})
        item2 = store.add_item(title="Approve PR", conversation_id="conv-done-codex")
        _target, _message, mode2 = store.answer_item(item2.id)
        self.assertEqual(mode2, "sent")
        self.assertNotIn("--type", log.read_text(encoding="utf-8"))

    def test_working_agy_with_idle_composer_is_handed_the_answer(self) -> None:
        # Background subagents make herdr report `working` on Antigravity while the main loop sits idle at `>`.
        screen = (
            "Waiting quietly on subagent.\n"
            + "─" * 40
            + "\n>\n"
            + "─" * 40
            + "\n  ● Agent(self: Reviewer) · Gemini Neon  Running command · 2m10s\n"
            + "─" * 40
            + "\n? for shortcuts                          auto · Gemini Neon · high · 1 subagent · /agents\n"
            + "  📁 ~/project  |  🤖 Gemini Neon (High)\n"
        )
        log = self._wake_fakes({"agent": "agy", "agent_status": "working", "pane_id": "w1:p1"}, screen=screen)
        item = store.add_item(title="Approve teardown", conversation_id="conv-sub-idle")
        _target, _message, mode = store.answer_item(item.id)
        self.assertEqual(mode, "sent")
        self.assertEqual(store.drain_pending_answers(conversation_id="conv-sub-idle"), [])
        self.assertIn("--type", log.read_text(encoding="utf-8"))

    def test_working_agy_with_active_turn_or_draft_keeps_the_queue(self) -> None:
        active_screen = (
            "⣽ Reading file...\n"
            + "─" * 40
            + "\n>\n"
            + "─" * 40
            + "\nesc to cancel                            auto · Gemini Neon · high\n"
            + "  📁 ~/project  |  🤖 Gemini Neon (High)\n"
        )
        log = self._wake_fakes({"agent": "agy", "agent_status": "working", "pane_id": "w1:p1"}, screen=active_screen)
        item = store.add_item(title="Active turn", conversation_id="conv-sub-busy")
        _target, _message, mode = store.answer_item(item.id)
        self.assertEqual(mode, "queued")
        self.assertFalse(log.exists())

        draft_screen = (
            "─" * 40
            + "\n> half-typed user message\n"
            + "─" * 40
            + "\n  ● Agent(self: Reviewer) · Gemini Neon  Running command\n"
            + "─" * 40
            + "\n                                         auto · Gemini Neon · high · 1 subagent\n"
            + "  📁 ~/project  |  🤖 Gemini Neon (High)\n"
        )
        log2 = self._wake_fakes({"agent": "agy", "agent_status": "working", "pane_id": "w1:p1"}, screen=draft_screen)
        item2 = store.add_item(title="User draft", conversation_id="conv-sub-draft")
        _target, _message, mode2 = store.answer_item(item2.id)
        self.assertEqual(mode2, "queued")
        self.assertFalse(log2.exists())

        prose_screen = "? for shortcuts mentioned in prose\n" + "─" * 40 + "\n>\n"
        log3 = self._wake_fakes({"agent": "agy", "agent_status": "working", "pane_id": "w1:p1"}, screen=prose_screen)
        item3 = store.add_item(title="Prose hint", conversation_id="conv-sub-prose")
        _target, _message, mode3 = store.answer_item(item3.id)
        self.assertEqual(mode3, "queued")
        self.assertFalse(log3.exists())

    def test_idle_codex_is_sent_to_without_typing(self) -> None:
        log = self._wake_fakes({"agent": "codex", "agent_status": "idle", "pane_id": "w1:p1"})
        item = store.add_item(title="Plug in", conversation_id="conv-wake")
        _target, _message, mode = store.answer_item(item.id)
        self.assertEqual(mode, "sent")
        self.assertNotIn("--type", log.read_text(encoding="utf-8"))

    def test_busy_agent_keeps_the_queue(self) -> None:
        log = self._wake_fakes({"agent": "agy", "agent_status": "working", "pane_id": "w1:p1"})
        item = store.add_item(title="Plug in", conversation_id="conv-wake")
        _target, _message, mode = store.answer_item(item.id)
        self.assertEqual(mode, "queued")
        self.assertFalse(log.exists())
        self.assertEqual(len(store.drain_pending_answers(conversation_id="conv-wake")), 1)

    def test_idle_pax_is_not_sent_to(self) -> None:
        log = self._wake_fakes({"agent": "pax", "agent_status": "idle", "pane_id": "w1:p1"})
        item = store.add_item(title="Plug in", conversation_id="conv-wake")
        _target, _message, mode = store.answer_item(item.id)
        self.assertEqual(mode, "queued")
        self.assertFalse(log.exists())

    def test_failed_wake_queues_with_the_reason(self) -> None:
        self._wake_fakes(
            {"agent": "agy", "agent_status": "idle", "pane_id": "w1:p1"},
            send_exit=1,
            send_err="herdr-send: w1:p1 is blocked on a dialog",
            screen=self._AGY_EMPTY_SCREEN,
        )
        item = store.add_item(title="Plug in", conversation_id="conv-wake")
        _target, message, mode = store.answer_item(item.id)
        self.assertEqual(mode, "queued")
        self.assertIn("Not sent straight to the idle agent", message)
        self.assertIn("blocked on a dialog", message)
        pending = store.drain_pending_answers(conversation_id="conv-wake")
        self.assertEqual(len(pending), 1)
        self.assertIn("Not sent straight", pending[0].text)

    def test_find_links_trims_trailing_punctuation(self) -> None:
        self.assertEqual(popup._find_links("see https://example.com/a?b=1."), [(4, 29, "https://example.com/a?b=1")])
        self.assertEqual(popup._find_links("(https://example.com/a)"), [(1, 22, "https://example.com/a")])
        self.assertEqual(popup._find_links("no links here"), [])
        two = popup._find_links("https://a.example/1 and https://b.example/2")
        self.assertEqual([url for _s, _e, url in two], ["https://a.example/1", "https://b.example/2"])

    def test_link_spans_emitted_per_wrapped_fragment(self) -> None:
        import io
        from unittest import mock as _mock

        out = io.StringIO()
        span = (8, 28, "https://example.com/abcdefghij", "https://example.com/abcdefghij", 0)
        with _mock.patch("sys.stdout", out):
            popup._emit_link_spans([span], 20)
        emitted = out.getvalue()
        self.assertEqual(emitted.count("\x1b]8;;https://example.com/abcdefghij\x07"), 2)
        self.assertIn("\x1b[1;9H", emitted)
        self.assertIn("\x1b[2;1H", emitted)

    def test_item_text_cannot_smuggle_terminal_escapes(self) -> None:
        # Item text is rendered to the terminal: ESC/BEL in a crafted link must not survive ingestion
        # or the raw OSC 8 emission (an OSC 52 clipboard write rode in a link URL verbatim once).
        item = store.add_item(
            title="Crafted\x1b]52;c;evil\x07",
            detail="Click [here](https://example.com/\x07\x1b]52;c;UFJPVkVOUTEyMw==\x07) now\nline\ttab",
            markdown=True,
            conversation_id="conv-evil",
        )
        self.assertNotIn("\x1b", item.title)
        self.assertNotIn("\x07", item.detail)
        self.assertIn("\nline\ttab", item.detail)

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            popup._emit_link_spans(
                [(0, 4, "https://example.com/\x07\x1b]52;c;evil\x07", "bad\x1b]52;c;evil\x07text", 0)], 80
            )
        emitted = buf.getvalue()
        self.assertNotIn("\x1b]52", emitted)
        self.assertEqual(emitted.count("\x1b]8;;"), 2)

    def test_sgr_for_attr_survives_the_italic_bit(self) -> None:
        # macOS curses defines A_ITALIC as 1<<31, past the C int pair_number parses: an emphasized link
        # span raised OverflowError there and crashed the TUI when its item was drawn on navigation.
        italic = getattr(curses, "A_ITALIC", 0)
        if not italic or italic < 2**31:
            self.skipTest("A_ITALIC does not overflow a C int on this platform")
        self.assertEqual(
            popup._sgr_for_attr(italic | curses.A_BOLD | curses.A_UNDERLINE), "\x1b[0;1;3;4m"
        )

    def test_tui_records_label_and_bare_link_spans(self) -> None:
        item = store.add_item(
            title="Links",
            detail="See [the docs](https://example.com/docs) or https://example.com/plain today",
            conversation_id="conv-links",
            markdown=True,
        )
        spans: list[tuple[int, int, str, str, int]] = []
        win = _FakeWindow([])
        with mock.patch.object(curses, "color_pair", return_value=0):
            popup._draw_tui(win, [item], 0, {}, {}, show_all=False, pane_id="w1:p1", flash="", link_spans_out=spans)  # type: ignore[arg-type]
        urls = [url for _s, _e, url, _t, _a in spans]
        self.assertIn("https://example.com/docs", urls)
        self.assertIn("https://example.com/plain", urls)
        self.assertTrue(any(span[3] == "the docs" for span in spans))

    def test_answer_formatting_matches_claude_plugin(self) -> None:
        action = store.add_item(title="Plug in SD card", conversation_id="conv-1")
        self.assertEqual(
            store.format_answer_message(action),
            f'The user marked done on the "Waiting on you" pane: Plug in SD card [{action.id}]',
        )
        self.assertEqual(
            store.format_answer_message(action, note="slot 2"),
            f'The user marked done on the "Waiting on you" pane: Plug in SD card [{action.id}]\nNote: slot 2',
        )

        choice_item = store.add_item(
            title="Pick color",
            options=("peach", "mauve"),
            conversation_id="conv-1",
        )
        self.assertEqual(
            store.format_answer_message(choice_item, choice="peach", note="nice contrast"),
            f'The user picked "peach" on the "Waiting on you" pane: Pick color [{choice_item.id}]\nNote: nice contrast',
        )

        text_item = store.add_item(title="Enter host alias", text_answer=True, conversation_id="conv-1")
        with self.assertRaises(ValueError):
            store.format_answer_message(text_item)
        self.assertEqual(
            store.format_answer_message(text_item, note="box-2"),
            f'The user replied on the "Waiting on you" pane: Enter host alias [{text_item.id}]\nbox-2',
        )

    def test_note_at_the_cap_stays_inline(self) -> None:
        item = store.add_item(title="Enter alias", text_answer=True, conversation_id="conv-1")
        note = "y" * store.NOTE_OVERFLOW_CHARS
        message = store.format_answer_message(item, note=note)
        self.assertIn(note, message)
        self.assertNotIn("saved to", message)

    def test_long_reply_is_saved_to_a_file_and_named_in_the_answer(self) -> None:
        item = store.add_item(title="Paste the log", text_answer=True, conversation_id="conv-1")
        note = "x" * (store.NOTE_OVERFLOW_CHARS + 1)
        message = store.format_answer_message(item, note=note)
        lines = message.splitlines()
        self.assertTrue(lines[0].startswith("The user replied"))
        self.assertNotIn(note, message)
        self.assertTrue(lines[1].startswith("Reply saved to "))
        path = Path(lines[1].removeprefix("Reply saved to ").split(" ")[0])
        self.assertEqual(path.parent, store.replies_dir())
        self.assertEqual(path.read_text(encoding="utf-8"), note + "\n")

    def test_long_note_with_choice_and_image_names_the_file_and_keeps_the_image(self) -> None:
        item = store.add_item(title="Pick color", options=("peach", "mauve"), conversation_id="conv-1")
        img = self.tmp / "shot.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n")
        note = "z" * (store.NOTE_OVERFLOW_CHARS + 1)
        _, _, mode = store.answer_item(item.id, choice="peach", note=note, images=(str(img),))
        self.assertEqual(mode, "queued")
        pending = store.drain_pending_answers(conversation_id="conv-1")
        self.assertEqual(len(pending), 1)
        self.assertNotIn(note, pending[0].text)
        self.assertIn("Note: saved to ", pending[0].text)
        self.assertIn(f"Image: {img}", pending[0].text)
        self.assertEqual(pending[0].images, (str(img),))

    def test_long_note_stays_inline_when_the_file_cannot_be_written(self) -> None:
        (self.tmp / "replies").write_text("not a directory", encoding="utf-8")
        item = store.add_item(title="Enter alias", text_answer=True, conversation_id="conv-1")
        note = "w" * (store.NOTE_OVERFLOW_CHARS + 1)
        message = store.format_answer_message(item, note=note)
        self.assertIn(note, message)

    def test_hook_delivers_queued_answer_on_stop_and_pre_invocation(self) -> None:
        hook.handle_hook(
            {
                "hookEventName": "SessionStart",
                "conversationId": "conv-42",
                "cwd": "/tmp/work",
            }
        )
        item = store.add_item(title="Run migration")
        self.assertEqual(item.conversation_id, "conv-42")

        _, _, mode = store.answer_item(item.id, note="done on staging")
        self.assertEqual(mode, "queued")

        stop_out = hook.handle_hook(
            {
                "hookEventName": "Stop",
                "conversationId": "conv-42",
                "terminationReason": "NO_TOOL_CALL",
            }
        )
        self.assertEqual(stop_out.get("decision"), "continue")
        reason = stop_out.get("reason")
        self.assertIsInstance(reason, str)
        assert isinstance(reason, str)
        self.assertIn(f"Run migration [{item.id}]", reason)
        self.assertIn("Note: done on staging", reason)

        # Drained once; subsequent Stop returns empty dict.
        self.assertEqual(
            hook.handle_hook(
                {
                    "hookEventName": "Stop",
                    "conversationId": "conv-42",
                    "terminationReason": "NO_TOOL_CALL",
                }
            ),
            {},
        )

        # PreInvocation injects userMessage when an answer was queued.
        item2 = store.add_item(title="Merge release PR", conversation_id="conv-42")
        store.answer_item(item2.id)
        pre_out = hook.handle_hook(
            {
                "hookEventName": "PreInvocation",
                "conversationId": "conv-42",
            }
        )
        steps = pre_out.get("injectSteps")
        self.assertIsInstance(steps, list)
        assert isinstance(steps, list)
        self.assertEqual(len(steps), 1)
        self.assertIn(f"Merge release PR [{item2.id}]", str(steps[0]))

    def test_statusline_renders_open_items_and_hides_when_empty(self) -> None:
        self.assertEqual(statusline.render_statusline({"conversation_id": "conv-9"}), "")
        store.add_item(title="Approve deploy", conversation_id="conv-9")
        rendered = statusline.render_statusline({"conversation_id": "conv-9"}, shortcut="prefix+y")
        self.assertIn("1 waiting on you", rendered)
        self.assertIn("Approve deploy", rendered)
        self.assertIn("prefix+y", rendered)

    def test_statusline_row_is_an_open_link_only_in_a_herdr_pane(self) -> None:
        store.add_item(title="Approve deploy", pane_id="w1:p1", conversation_id="conv-link")
        with mock.patch.object(store, "resolve_client_pane", return_value="w1:p1"):
            linked = statusline.render_statusline({"conversation_id": "conv-link"})
        self.assertTrue(linked.startswith("\x1b]8;;woy:open\x1b\\"))
        self.assertTrue(linked.endswith("\x1b]8;;\x1b\\"))
        with mock.patch.object(store, "resolve_client_pane", return_value=None):
            self.assertNotIn("\x1b]8;", statusline.render_statusline({"conversation_id": "conv-link"}))

    def test_tui_header_has_a_close_link_with_and_without_items(self) -> None:
        item = store.add_item(title="Close me", conversation_id="conv-close")
        for items in ([item], []):
            spans: list[tuple[int, int, str, str, int]] = []
            with mock.patch.object(curses, "color_pair", return_value=0):
                popup._draw_tui(_FakeWindow([]), items, 0, {}, {}, show_all=False, pane_id="w1:p1", flash="", link_spans_out=spans)  # type: ignore[arg-type]
            self.assertEqual([(url, text) for _s, _e, url, text, _a in spans], [("woy:close", "✕ close (ctrl+click)")])

    def test_close_click_signals_only_the_popup(self) -> None:
        def reply(*argvs: list[str]) -> dict[str, object]:
            processes = [{"argv": argv, "pid": 100 + n} for n, argv in enumerate(argvs)]
            return {"result": {"process_info": {"foreground_processes": processes}}}

        self.assertEqual(click.popup_pids(reply(["python3", "../scripts/popup.py"])), [100])
        self.assertEqual(click.popup_pids(reply(["caffeinate"], ["python3", "/x/scripts/popup.py"])), [101])
        self.assertEqual(click.popup_pids(reply(["agy"], ["python3", "server.py"], ["vim", "popup.py"])), [])
        self.assertEqual(click.popup_pids({"error": {"code": "pane_not_found"}}), [])

    def test_mcp_stdio_ndjson_and_content_length(self) -> None:
        env = dict(os.environ)
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "add", "arguments": {"title": "Check CI"}},
            },
        ]
        stdin_data = "\n".join(json.dumps(req) for req in requests) + "\n"
        proc = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "mcp_server.py")],
            input=stdin_data,
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=True,
        )
        responses = [json.loads(line) for line in proc.stdout.strip().splitlines()]
        self.assertEqual(len(responses), 3)
        self.assertEqual(responses[0]["id"], 1)
        tool_names = [t["name"] for t in responses[1]["result"]["tools"]]
        self.assertEqual(tool_names, ["add", "resolve", "list"])
        add_text = responses[2]["result"]["content"][0]["text"]
        self.assertIn("Added as ", add_text)

        # Also test Content-Length framing for resolve.
        added_id = add_text.split("Added as ")[1].split(".")[0]
        res_req = json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "resolve", "arguments": {"id": added_id}},
            }
        ).encode("utf-8")
        framed = f"Content-Length: {len(res_req)}\r\n\r\n".encode("ascii") + res_req
        proc2 = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "mcp_server.py")],
            input=framed,
            capture_output=True,
            env=env,
            timeout=10,
            check=True,
        )
        self.assertTrue(proc2.stdout.startswith(b"Content-Length:"))
        body = proc2.stdout.split(b"\r\n\r\n", 1)[1]
        res_resp = json.loads(body.decode("utf-8"))
        self.assertEqual(res_resp["result"]["content"][0]["text"], f"Removed {added_id}.")

    def test_herdr_sync_and_idle_reply_leaves_composer_alone(self) -> None:
        log_file = self.tmp / "herdr.log"
        fake_herdr = self.tmp / "herdr"
        fake_herdr.write_text(
            "#!/usr/bin/env bash\n"
            f'echo "$@" >> "{log_file}"\n'
            'if [ "$1" = "agent" ] && [ "$2" = "get" ]; then\n'
            '  echo \'{"result":{"agent":{"agent_status":"idle"}}}\'\n'
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_herdr.chmod(fake_herdr.stat().st_mode | stat.S_IXUSR)

        os.environ.pop("WAITING_ON_YOU_SKIP_HERDR", None)
        os.environ["HERDR_BIN_PATH"] = str(fake_herdr)

        item = store.add_item(title="Plug in key", conversation_id="conv-7")
        _, message, mode = store.answer_item(item.id)
        self.assertEqual(mode, "queued")
        self.assertEqual(
            hook.handle_hook({"hookEventName": "PreInvocation", "conversationId": "conv-7"}),
            {"injectSteps": [{"userMessage": message}]},
        )

        logged = log_file.read_text(encoding="utf-8").splitlines()
        self.assertIn("pane report-metadata w1:p1 --source waiting-on-you --token waiting_on_you=1", logged)
        self.assertIn("pane report-metadata w1:p1 --source waiting-on-you --clear-token waiting_on_you", logged)
        self.assertFalse(any(line.startswith(("agent prompt ", "pane send-")) for line in logged))

    def _fake_relay(self, rc: int = 0, stderr: str = "") -> Path:
        """Puts a woy-relay on PATH that records its one argument and exits with rc."""
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir(exist_ok=True)
        log = self.tmp / "relay.log"
        relay = bin_dir / "woy-relay"
        relay.write_text(
            f'#!/usr/bin/env bash\nprintf "%s\\n" "$@" >> "{log}"\nprintf "%s\\n" "{stderr}" >&2\nexit {rc}\n',
            encoding="utf-8",
        )
        relay.chmod(relay.stat().st_mode | stat.S_IXUSR)
        os.environ["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"
        return log

    def _routed(self, title: str = "Enqueue #42?") -> store.WaitingItem:
        route = store.clean_route(
            {"agent": "gates-mgr", "ref": "enqueue #42?", "followups": {"yes": "Enqueue it.", "maybe": "dropped"}},
            ("yes", "no"),
        )
        return store.add_item(title=title, options=("yes", "no"), conversation_id="conv-r", route=route)

    def test_routed_press_goes_through_woy_relay_and_leaves_a_notice(self) -> None:
        log = self._fake_relay()
        item = self._routed('Enqueue #42 "now"? $(rm -rf ~)')
        self.assertEqual(store.list_items(conversation_id="conv-r")[0].route, item.route)

        _, _, mode = store.answer_item(item.id, choice="yes")
        self.assertEqual(mode, "relayed to gates-mgr")
        self.assertEqual(json.loads(bytes.fromhex(log.read_text(encoding="utf-8").strip())), {
            "agent": "gates-mgr",
            "ref": "enqueue #42?",
            "choice": "yes",
            "title": 'Enqueue #42 "now"? $(rm -rf ~)',
            "followup": "Enqueue it.",
            "pane": "w1:p1",
        })
        self.assertEqual(store.list_items(conversation_id="conv-r"), [])
        self.assertEqual(store.drain_pending_answers(conversation_id="conv-r"), [])
        self.assertEqual(
            [n.text for n in store.drain_notices(conversation_id="conv-r")],
            [f'The user picked "yes" on the "Waiting on you" pane: Enqueue #42 "now"? $(rm -rf ~) [{item.id}]; '
             "woy-relay delivered it to gates-mgr"],
        )

    def test_routed_item_answered_otherwise_is_delivered_with_the_reason(self) -> None:
        log = self._fake_relay(rc=3, stderr="herdr-send: gates-mgr took the message but started no turn")
        cases = [
            ({"choice": "yes", "note": "after CI"}, "the user added a note or an image"),
            ({"note": "ask me tomorrow", "note_alone": True}, "the user answered without picking an option"),
            ({}, "the user answered without picking an option"),
            (
                {"choice": "no"},
                "woy-relay exited 3, delivery unconfirmed: herdr-send: gates-mgr took the message but started no turn",
            ),
        ]
        for kwargs, why in cases:
            item = self._routed()
            _, message, mode = store.answer_item(item.id, **kwargs)
            self.assertEqual(mode, "queued")
            self.assertEqual(message.splitlines()[-1], f"Routed to gates-mgr, not relayed: {why}.")
            self.assertEqual([a.text for a in store.drain_pending_answers(conversation_id="conv-r")], [message])
        self.assertEqual(len(log.read_text(encoding="utf-8").splitlines()), 1)

        os.environ["PATH"] = "/nonexistent"
        item = self._routed()
        _, message, _ = store.answer_item(item.id, choice="yes")
        self.assertTrue(message.endswith("Routed to gates-mgr, not relayed: woy-relay is not on PATH."))

    def test_an_interrupted_relay_still_delivers_the_answer(self) -> None:
        item = self._routed()
        with mock.patch.object(store, "_relay", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            store.answer_item(item.id, choice="yes")
        [pending] = store.drain_pending_answers(conversation_id="conv-r")
        self.assertTrue(pending.text.endswith(
            "Routed to gates-mgr, not relayed: the relay was interrupted (KeyboardInterrupt), delivery unconfirmed."
        ))

    def test_a_relay_timeout_stops_woy_relay_and_its_children(self) -> None:
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        late = self.tmp / "late"
        relay = bin_dir / "woy-relay"
        relay.write_text(
            f'#!/usr/bin/env bash\n(trap "" TERM; sleep 3; touch "{late}") &\nsleep 30\n', encoding="utf-8"
        )
        relay.chmod(0o755)
        os.environ["PATH"] = f"{bin_dir}:{os.environ.get('PATH', '')}"
        item = self._routed()
        with mock.patch.object(store, "RELAY_TIMEOUT_SECONDS", 1):
            _, message, _ = store.answer_item(item.id, choice="yes")
        self.assertTrue(message.endswith("not relayed: woy-relay timed out after 1 s, delivery unconfirmed."))
        time.sleep(3.5)
        self.assertFalse(late.exists())

    def test_mcp_add_takes_a_route_with_options_only(self) -> None:
        for args in (
            {"title": "X", "route": {"agent": "gates-mgr", "ref": "r"}},
            {"title": "X", "options": ["a"], "route": {"agent": " ", "ref": "r"}},
            {"title": "X", "options": ["a"], "route": "gates-mgr"},
        ):
            result = mcp_server.handle_tool_call("add", args)
            self.assertTrue(result.get("isError"), args)
            self.assertEqual(result["content"], [{"type": "text", "text": store.ROUTE_ERROR}])
        added = mcp_server.handle_tool_call(
            "add",
            {"title": "X", "options": ["a", "b"], "route": {"agent": "gates-mgr", "ref": "r", "followups": {"b": "go"}}},
        )
        self.assertNotIn("isError", added)
        [item] = store.list_items(all_panes=True)
        self.assertEqual(item.route, store.Route(agent="gates-mgr", ref="r", followups=(("b", "go"),)))

    def test_popup_cli_subcommands(self) -> None:
        item = store.add_item(
            title="Pick deploy target",
            detail="staging or prod",
            options=("staging", "prod"),
            conversation_id="conv-cli",
        )
        env = dict(os.environ)

        listed = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "popup.py"), "list", "--all"],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=True,
        )
        self.assertIn(f"{store.created_line(item)} [{item.id}] Pick deploy target", listed.stdout)

        answered = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "popup.py"),
                "answer",
                item.id,
                "--choice",
                "staging",
                "--note",
                "verify first",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=True,
        )
        self.assertIn(f"Answered [{item.id}]", answered.stdout)
        pending = store.drain_pending_answers(conversation_id="conv-cli")
        self.assertEqual(len(pending), 1)
        self.assertIn('The user picked "staging"', pending[0].text)
        self.assertIn("Note: verify first", pending[0].text)

        item2 = store.add_item(title="Multi CLI", conversation_id="conv-cli")
        subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "popup.py"),
                "answer",
                item2.id,
                "--note",
                "alpha",
                "--note",
                "beta",
            ],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
            check=True,
        )
        [pending2] = store.drain_pending_answers(conversation_id="conv-cli")
        self.assertTrue(pending2.text.endswith("Notes:\n- alpha\n- beta"), pending2.text)

    def test_current_herdr_pane_prefers_active_pane_env(self) -> None:
        os.environ["HERDR_PANE_ID"] = "w1:p99"
        os.environ["HERDR_ACTIVE_PANE_ID"] = "w1:p2"
        store.record_pane_session("w1:p2", "conv-from-store", "/tmp/work")

        # When herdr is skipped, falls back to recorded pane_sessions for HERDR_ACTIVE_PANE_ID.
        self.assertEqual(store.current_herdr_pane(), ("w1:p2", "conv-from-store"))

        # When herdr is available, queries `herdr agent get <HERDR_ACTIVE_PANE_ID>`.
        log_file = self.tmp / "herdr-active.log"
        fake_herdr = self.tmp / "herdr-active"
        fake_herdr.write_text(
            "#!/usr/bin/env bash\n"
            f'echo "$@" >> "{log_file}"\n'
            'if [ "$1" = "agent" ] && [ "$2" = "get" ] && [ "$3" = "w1:p2" ]; then\n'
            '  echo \'{"result":{"agent":{"agent_session":{"value":"conv-from-herdr"}}}}\'\n'
            "  exit 0\n"
            "fi\n"
            'echo \'{"result":{"pane":{"pane_id":"w1:p99"}}}\'\n'
            "exit 0\n",
            encoding="utf-8",
        )
        fake_herdr.chmod(fake_herdr.stat().st_mode | stat.S_IXUSR)
        os.environ.pop("WAITING_ON_YOU_SKIP_HERDR", None)
        os.environ["HERDR_BIN_PATH"] = str(fake_herdr)

        self.assertEqual(store.current_herdr_pane(), ("w1:p2", "conv-from-herdr"))
        logged = log_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(logged, ["agent get w1:p2"])

    def _run_fake_tui(
        self,
        events: list[int | Callable[[], int]],
        *,
        wch_events: list[str | int | None] | None = None,
        initial_all: bool = False,
    ) -> _FakeWindow:
        win = _FakeWindow(events, wch_events=wch_events)
        with (
            mock.patch.object(curses, "curs_set"),
            mock.patch.object(curses, "use_default_colors"),
            mock.patch.object(curses, "has_colors", return_value=False),
            mock.patch.object(curses, "color_pair", return_value=0),
        ):
            popup._run_tui(win, initial_all=initial_all)  # type: ignore[arg-type]
        return win

    def test_tui_closes_when_last_item_answered(self) -> None:
        item = store.add_item(title="Approve deploy", conversation_id="conv-tui")
        other = store.add_item(title="Other pane task", pane_id="w1:p2", conversation_id="conv-other")
        win = self._run_fake_tui([ord("\n")])
        self.assertEqual(win.getch_calls, 1)
        self.assertEqual(store.list_items(pane_id="w1:p1", conversation_id="conv-tui"), [])
        self.assertEqual([i.id for i in store.list_items(all_panes=True)], [other.id])
        pending = store.drain_pending_answers(conversation_id="conv-tui")
        self.assertEqual(len(pending), 1)
        self.assertIn(item.id, pending[0].text)

    def test_tui_closes_after_dismiss_and_external_resolve(self) -> None:
        item1 = store.add_item(title="First item", conversation_id="conv-tui")
        item2 = store.add_item(title="Second item", conversation_id="conv-tui")

        def resolve_second() -> int:
            store.resolve_item(item2.id)
            return -1

        win = self._run_fake_tui([ord("d"), ord("y"), resolve_second])
        self.assertEqual(win.getch_calls, 3)
        self.assertEqual(store.list_items(all_panes=True), [])
        self.assertIsNone(store.resolve_item(item1.id))
        # The dismissal waits for the agent's next turn as a notice; it sends no answer, so it starts no turn.
        self.assertEqual(store.drain_pending_answers(conversation_id="conv-tui"), [])
        notices = store.drain_notices(conversation_id="conv-tui")
        self.assertEqual(
            [n.text for n in notices],
            [f'The user dismissed without answering on the "Waiting on you" pane: First item [{item1.id}]'],
        )

    def test_tui_dismiss_asks_first_and_any_other_key_keeps_the_item(self) -> None:
        item = store.add_item(title="Keep me", conversation_id="conv-tui")
        win = self._run_fake_tui([ord("d"), ord("n"), ord("d"), 27, ord("q")])
        self.assertEqual(win.getch_calls, 5)
        self.assertIn(f"Dismiss [{item.id}] without answering? (y/n)", win.texts)
        self.assertEqual([i.id for i in store.list_items(all_panes=True)], [item.id])
        self.assertEqual(store.drain_notices(conversation_id="conv-tui"), [])

    def test_tui_stays_open_when_started_empty_and_on_scope_toggle(self) -> None:
        # Item lives in a different pane; current pane w1:p1 starts empty.
        store.add_item(title="Other pane item", pane_id="w1:p2", conversation_id="conv-other")

        # Toggling to all panes and back to empty current pane does not auto-close.
        win = self._run_fake_tui([ord("a"), ord("a"), ord("q")])
        self.assertEqual(win.getch_calls, 3)

        # Answering the last item after switching to all panes closes the TUI.
        win2 = self._run_fake_tui([ord("a"), ord("\n")])
        self.assertEqual(win2.getch_calls, 2)
        self.assertEqual(store.list_items(all_panes=True), [])

    def test_tui_raw_arrow_sequences_navigate(self) -> None:
        # A terminal or herdr can send arrows as raw CSI/SS3 sequences that terminfo keypad translation does
        # not turn into KEY_UP/KEY_DOWN (normal-mode CSI under xterm-256color). The TUI must navigate on
        # those sequences and stay open, not swallow them or read a split sequence as a lone Esc.
        first = store.add_item(title="First", conversation_id="conv-arrows")
        second = store.add_item(title="Second", conversation_id="conv-arrows")
        self._run_fake_tui([27, ord("\n"), ord("q")], wch_events=["[", "B"])  # CSI Down, then Enter answers Second.
        self.assertEqual([i.id for i in store.list_items(all_panes=True)], [first.id])
        pending = store.drain_pending_answers(conversation_id="conv-arrows")
        self.assertEqual(len(pending), 1)
        self.assertIn(second.id, pending[0].text)

        store.resolve_item(first.id)
        first = store.add_item(title="First2", conversation_id="conv-arrows2")
        second = store.add_item(title="Second2", conversation_id="conv-arrows2")
        self._run_fake_tui([27, ord("\n"), ord("q")], wch_events=["[", "A"])  # CSI Up wraps to Second.
        self.assertEqual([i.id for i in store.list_items(all_panes=True)], [first.id])
        pending = store.drain_pending_answers(conversation_id="conv-arrows2")
        self.assertEqual(len(pending), 1)
        self.assertIn(second.id, pending[0].text)

        store.resolve_item(first.id)
        first = store.add_item(title="First3", conversation_id="conv-arrows3")
        second = store.add_item(title="Second3", conversation_id="conv-arrows3")
        self._run_fake_tui([27, ord("\n"), ord("q")], wch_events=["O", "B"])  # SS3 Down, then Enter answers Second.
        self.assertEqual([i.id for i in store.list_items(all_panes=True)], [first.id])
        pending = store.drain_pending_answers(conversation_id="conv-arrows3")
        self.assertEqual(len(pending), 1)
        self.assertIn(second.id, pending[0].text)

    def test_slice_prompt_line_respects_wide_chars_and_cursor(self) -> None:
        buf = list("a" * 5 + "🤫" * 6)
        shown, cursor_off, view_start = popup._slice_prompt_line(buf, len(buf), 10, 0)
        self.assertLessEqual(popup._str_width(shown), 10)
        self.assertEqual(view_start, 8)
        self.assertLessEqual(cursor_off, 10)
        # Moving cursor to index 0 scrolls back to the start cleanly.
        shown0, cursor_off0, view_start0 = popup._slice_prompt_line(buf, 0, 10, view_start)
        self.assertEqual(view_start0, 0)
        self.assertEqual(cursor_off0, 0)
        self.assertLessEqual(popup._str_width(shown0), 10)
        self.assertTrue(shown0.startswith("aaaaa"))
        # Newline expands to " ↵ " (3 cols) and combining marks stay attached (0 cols).
        shown_nl, cursor_nl, _ = popup._slice_prompt_line(list("e\u0301\nx"), 2, 10, 0)
        self.assertEqual(shown_nl, "e\u0301 ↵ x")
        self.assertEqual(cursor_nl, 1)
        _, cursor_after_nl, _ = popup._slice_prompt_line(list("e\u0301\nx"), 3, 10, 0)
        self.assertEqual(cursor_after_nl, 4)

    def test_tui_prompt_cursor_arrows_and_mid_line_edits(self) -> None:
        store.add_item(title="Edit mid-line", text_answer=True, conversation_id="conv-cursor")
        self._run_fake_tui(
            [ord("n"), ord("\n")],
            wch_events=[
                *"acdf",
                curses.KEY_LEFT,  # before f
                "\x1b",
                *"[D",  # raw CSI Left -> before d
                "\x1b",
                *"OD",  # raw SS3 Left -> before c
                "b",  # insert b -> abcdf
                curses.KEY_RIGHT,  # after c
                "\x1b",
                *"[C",  # raw CSI Right -> after d
                "e",  # insert e -> abcdef
                "\x1b",
                *"[3~",  # Delete f -> abcde
                "\x1b",
                *"[H",  # Home -> before a
                curses.KEY_DC,  # Delete a -> bcde
                "\x05",  # End -> after e
                *" word",
                "\x1b",
                *"[1;3D",  # Option+Left -> before word
                *"mid ",  # -> bcde mid word
                "\x1b",
                *"[1;3C",  # Option+Right -> after word
                "!",  # -> bcde mid word!
                "\x1b",
                *"[200~",
                *"?",
                *"\x1b[201~",
                "\x01",  # Ctrl+A -> before b
                "a",  # -> abcde mid word!?
                "\n",
            ],
        )
        [pending] = store.drain_pending_answers(conversation_id="conv-cursor")
        self.assertTrue(pending.text.endswith("abcde mid word!?"), pending.text)

    def test_pty_prompt_wide_emoji_and_arrow_editing(self) -> None:
        item = store.add_item(title="Emoji paste", text_answer=True, conversation_id="conv-emoji-pty")
        # Both unbracketed text with a wide emoji crossing the right edge and bracketed wide emoji must not crash.
        unbracketed_text = "x" * 165 + " — " + "🤫" * 10 + " tail"
        master_fd, slave_fd = pty.openpty()
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 48, 183, 0, 0))
        env = dict(os.environ)
        env["TERM"] = "xterm-256color"
        env["LC_ALL"] = "en_US.UTF-8"
        env["LANG"] = "en_US.UTF-8"
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS_DIR / "popup.py")],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            close_fds=True,
        )
        os.close(slave_fd)
        captured = bytearray()

        def drain(wait_s: float) -> None:
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                ready, _, _ = select.select([master_fd], [], [], 0.05)
                if not ready:
                    continue
                try:
                    chunk = os.read(master_fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                captured.extend(chunk)

        try:
            drain(0.5)
            os.write(master_fd, b"n")
            drain(0.2)
            os.write(master_fd, unbracketed_text.encode("utf-8"))
            drain(0.4)
            # Move left 5 chars (before " tail") with raw CSI Left and insert "ok"
            os.write(master_fd, b"\x1b[D" * 5 + b" ok")
            drain(0.2)
            os.write(master_fd, b"\r")
            drain(0.3)
            # Edit note again, append bracketed wide emoji right at column edge
            os.write(master_fd, b"e")
            drain(0.2)
            os.write(master_fd, b"\x1b[200~" + (" " + "🤫" * 20).encode("utf-8") + b"\x1b[201~")
            drain(0.3)
            os.write(master_fd, b"\r")
            drain(0.3)
            os.write(master_fd, b"\r")
            drain(0.4)
            rc = proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            os.close(master_fd)

        self.assertEqual(rc, 0, captured.decode("utf-8", errors="replace"))
        [pending] = store.drain_pending_answers(conversation_id="conv-emoji-pty")
        self.assertIn(item.id, pending.text)
        self.assertTrue(pending.text.endswith("ok tail " + "🤫" * 20), pending.text)

    def test_tui_option_backspace_deletes_a_word_and_a_lone_esc_still_cancels_or_closes(self) -> None:
        item = store.add_item(title="Pick", options=("first", "second"), conversation_id="conv-keys")
        # Option+Backspace sends Esc then DEL: in the note it deletes "there", in the list it does nothing.
        self._run_fake_tui(
            [ord("n"), 27, ord("n"), ord("\n")],
            wch_events=[*"hi there", "\x1b", "\x7f", "\n", None, "\x7f", *" lost", "\x1b"],
        )
        pending = store.drain_pending_answers(conversation_id="conv-keys")
        self.assertEqual(len(pending), 1)
        self.assertIn('picked "first"', pending[0].text)
        self.assertIn(item.id, pending[0].text)
        self.assertTrue(pending[0].text.endswith("Note: hi"), pending[0].text)

        store.add_item(title="Stay", conversation_id="conv-keys")
        win = self._run_fake_tui([27])
        self.assertEqual(win.getch_calls, 1)

    def test_tui_ctrl_w_kitty_alt_backspace_and_shift_enter_in_note(self) -> None:
        item = store.add_item(title="Explain", text_answer=True, conversation_id="conv-kitty")
        self._run_fake_tui(
            [ord("n"), ord("\n")],
            wch_events=[
                *"one two",
                "\x17",  # Ctrl+W deletes "two"
                *"three",
                "\x1b",
                *"[127;3u",  # Kitty Alt+Backspace deletes "three"
                *"four",
                "\x1b",
                *"[13;2u",  # Kitty Shift+Enter inserts newline without submitting
                *"line2",
                "\n",
            ],
        )
        pending = store.drain_pending_answers(conversation_id="conv-kitty")
        self.assertEqual(len(pending), 1)
        self.assertIn(item.id, pending[0].text)
        self.assertTrue(pending[0].text.endswith("one four\nline2"), pending[0].text)

    def test_tui_bracketed_paste_stays_text_in_the_note_and_is_ignored_in_the_list(self) -> None:
        item = store.add_item(title="Pick", options=("first", "second"), conversation_id="conv-paste")
        paste = ["\x1b", *"[200~", *"one.\r\r2 dy\nthree", *"\x1b[201~"]
        self._run_fake_tui(
            [27, ord("n"), ord("\n")],
            wch_events=[*paste[1:], *paste, "\n"],
        )
        pending = store.drain_pending_answers(conversation_id="conv-paste")
        self.assertEqual(len(pending), 1)
        self.assertIn('picked "first"', pending[0].text)
        self.assertIn(item.id, pending[0].text)
        self.assertTrue(pending[0].text.endswith("Note: one. 2 dy three"), pending[0].text)

    def test_tui_line_break_in_an_unframed_burst_is_a_space(self) -> None:
        item = store.add_item(title="Pick", options=("first", "second"), conversation_id="conv-burst")
        self._run_fake_tui([ord("n"), ord("\n")], wch_events=[*"one.", "\r", "\r", *"two", "\r"])
        pending = store.drain_pending_answers(conversation_id="conv-burst")
        self.assertEqual(len(pending), 1)
        self.assertIn(item.id, pending[0].text)
        self.assertTrue(pending[0].text.endswith("Note: one. two"), pending[0].text)

    def test_tui_ctrl_v_pastes_image_via_cc_clip_in_list_and_prompt(self) -> None:
        img1 = self.tmp / "shot1.png"
        img2 = self.tmp / "shot2.png"
        img1.write_bytes(b"\x89PNG\r\n\x1a\n")
        img2.write_bytes(b"\x89PNG\r\n\x1a\n")

        fake_bin = self.tmp / "bin"
        fake_bin.mkdir()
        counter_file = self.tmp / "paste-count"
        fake_cc_clip = fake_bin / "cc-clip"
        fake_cc_clip.write_text(
            "#!/usr/bin/env bash\n"
            'if [ "$1" = "paste" ]; then\n'
            f'  if [ ! -f "{counter_file}" ]; then\n'
            f'    echo 1 > "{counter_file}"\n'
            f'    echo "{img1}"\n'
            "  else\n"
            f'    echo "{img2}"\n'
            "  fi\n"
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        fake_cc_clip.chmod(fake_cc_clip.stat().st_mode | stat.S_IXUSR)
        os.environ["PATH"] = f"{fake_bin}:{os.environ.get('PATH', '')}"

        # Ctrl+V on main view attaches img1, then `r` sends an image-only reply.
        item1 = store.add_item(title="Show error screenshot", text_answer=True, conversation_id="conv-img")
        win1 = self._run_fake_tui([22, ord("r")])
        self.assertEqual(win1.getch_calls, 2)
        pending1 = store.drain_pending_answers(conversation_id="conv-img")
        self.assertEqual(len(pending1), 1)
        self.assertEqual(pending1[0].images, (str(img1),))
        self.assertIn(f"Image: {img1}", pending1[0].text)
        self.assertIn(item1.id, pending1[0].text)

        # Ctrl+V inside `_prompt_line` attaches img2 alongside typed text.
        item2 = store.add_item(title="Explain screenshot", text_answer=True, conversation_id="conv-img")
        win2 = self._run_fake_tui([ord("n"), ord("\n")], wch_events=["o", "k", "\x16", "\n"])
        self.assertEqual(win2.getch_calls, 2)
        pending2 = store.drain_pending_answers(conversation_id="conv-img")
        self.assertEqual(len(pending2), 1)
        self.assertEqual(pending2[0].images, (str(img2),))
        self.assertIn("ok", pending2[0].text)
        self.assertIn(f"Image: {img2}", pending2[0].text)
        self.assertIn(item2.id, pending2[0].text)

    def test_tui_edit_single_note_updates_and_clears(self) -> None:
        item = store.add_item(title="Single edit", conversation_id="conv-edit1")
        # `e` with no notes flashes hint; `n` adds one; `e` edits directly; clearing deletes it.
        win = self._run_fake_tui(
            [ord("e"), ord("n"), ord("e"), ord("e"), ord("q")],
            wch_events=[
                *"first",
                "\n",
                None,
                *" v2",
                "\n",
                None,
                *("\x7f" * 8),
                "\n",
                None,
            ],
        )
        joined = "\n".join(win.texts)
        self.assertIn("No notes to edit", joined)
        self.assertIn("Note: first v2", joined)
        self.assertEqual(store.load_drafts(), {})

        # Verify updated single note is sent on Enter.
        self._run_fake_tui(
            [ord("n"), ord("e"), ord("\n")],
            wch_events=[*"hello", "\n", None, *" world", "\n", None],
        )
        [pending] = store.drain_pending_answers(conversation_id="conv-edit1")
        self.assertTrue(pending.text.endswith("Note: hello world"), pending.text)

    def test_tui_edit_picker_number_arrow_delete_and_cancel(self) -> None:
        item = store.add_item(title="Pick notes", conversation_id="conv-picker")
        win = self._run_fake_tui(
            [
                ord("n"),
                ord("n"),
                ord("n"),
                ord("e"),
                ord("2"),  # picker: press 2 to edit note 2 directly
                ord("e"),
                27,  # picker: raw CSI Down (to note 2)
                curses.KEY_DOWN,  # picker: Down (to note 3)
                ord("\n"),  # picker: Enter to edit note 3
                ord("e"),
                ord("d"),  # picker: delete note 1
                27,  # picker: lone Esc cancels picker without closing TUI
                ord("r"),  # submit remaining 2 notes alone
            ],
            wch_events=[
                *"one",
                "\n",
                None,
                *"two",
                "\n",
                None,
                *"three",
                "\n",
                None,
                *" edited",
                "\n",
                None,
                "[",
                "B",
                *" edited",
                "\n",
                None,
                None,  # lone Esc in picker
            ],
        )
        self.assertIn("Edit note: 1-3", "\n".join(win.texts))
        [pending] = store.drain_pending_answers(conversation_id="conv-picker")
        self.assertEqual(
            pending.text,
            f'The user replied on the "Waiting on you" pane: Pick notes [{item.id}]\n- two edited\n- three edited',
        )

    def test_tui_text_answer_multinotes_and_direct_enter(self) -> None:
        multi = store.add_item(title="Multi reply", text_answer=True, conversation_id="conv-ta")
        self._run_fake_tui(
            [ord("n"), ord("n"), ord("\n")],
            wch_events=[*"first point", "\n", None, *"second point", "\n", None],
        )
        [pending] = store.drain_pending_answers(conversation_id="conv-ta")
        self.assertEqual(
            pending.text,
            f'The user replied on the "Waiting on you" pane: Multi reply [{multi.id}]\n- first point\n- second point',
        )

        quick = store.add_item(title="Quick reply", text_answer=True, conversation_id="conv-ta")
        self._run_fake_tui([ord("\n")], wch_events=[*"just one", "\n"])
        [pending_q] = store.drain_pending_answers(conversation_id="conv-ta")
        self.assertEqual(
            pending_q.text,
            f'The user replied on the "Waiting on you" pane: Quick reply [{quick.id}]\njust one',
        )

    def test_pty_multinote_add_edit_and_submit(self) -> None:
        item = store.add_item(
            title="Review link item",
            detail="Check [docs](https://example.com/docs) before shipping.",
            markdown=True,
            conversation_id="conv-pty",
        )
        master_fd, slave_fd = pty.openpty()
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 30, 100, 0, 0))
        env = dict(os.environ)
        env["TERM"] = "xterm-256color"
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS_DIR / "popup.py")],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            close_fds=True,
        )
        os.close(slave_fd)
        captured = bytearray()

        def drain(wait_s: float) -> None:
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                ready, _, _ = select.select([master_fd], [], [], 0.05)
                if not ready:
                    continue
                try:
                    chunk = os.read(master_fd, 4096)
                except OSError:
                    break
                if not chunk:
                    break
                captured.extend(chunk)

        try:
            drain(0.5)
            for payload, pause in (
                (b"n", 0.15),
                (b"first note\r", 0.25),
                (b"n", 0.15),
                (b"second note\r", 0.25),
                (b"e", 0.15),
                (b"2", 0.15),
                (b"\x7f\x7f\x7f\x7fupdated\r", 0.25),
                (b"\r", 0.4),
            ):
                os.write(master_fd, payload)
                drain(pause)
            rc = proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            os.close(master_fd)

        self.assertEqual(rc, 0, captured.decode("utf-8", errors="replace"))
        [pending] = store.drain_pending_answers(conversation_id="conv-pty")
        self.assertEqual(
            pending.text,
            f'The user marked done on the "Waiting on you" pane: Review link item [{item.id}]\nNotes:\n- first note\n- second updated',
        )

    def test_queue_delivery_skips_herdr_prompt_and_preserves_images(self) -> None:
        log_file = self.tmp / "herdr-queue.log"
        fake_herdr = self.tmp / "herdr-queue"
        fake_herdr.write_text(
            "#!/usr/bin/env bash\n"
            f'echo "$@" >> "{log_file}"\n'
            'if [ "$1" = "agent" ] && [ "$2" = "get" ]; then\n'
            '  echo \'{"result":{"agent":{"agent_status":"idle"}}}\'\n'
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_herdr.chmod(fake_herdr.stat().st_mode | stat.S_IXUSR)
        os.environ.pop("WAITING_ON_YOU_SKIP_HERDR", None)
        os.environ["HERDR_BIN_PATH"] = str(fake_herdr)

        img = self.tmp / "pax-shot.png"
        img.write_bytes(b"\x89PNG\r\n\x1a\n")
        item = store.add_item(title="Check UI", conversation_id="conv-pax")
        _, _, mode = store.answer_item(item.id, note="see attached", images=(str(img),))
        self.assertEqual(mode, "queued")

        pending = store.drain_pending_answers(conversation_id="conv-pax")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].images, (str(img),))
        logged = log_file.read_text(encoding="utf-8").splitlines()
        self.assertFalse(any(line.startswith("agent prompt") for line in logged))

    CONV = "00000000-0000-4000-8000-000000000001"

    def _poller(self) -> store.WatchPoller:
        poller = store.WatchPoller(agy_tasks.TaskEnds())
        self.pollers.append(poller)
        return poller

    def _wait_for(self, condition: Callable[[], bool], timeout: float = 10.0) -> None:
        deadline = time.monotonic() + timeout
        while not condition():
            if time.monotonic() > deadline:
                self.fail("condition not met in time")
            time.sleep(0.05)

    def _message(self, conversation: str, sender: str, content: str, *, timestamp: str | None = None) -> None:
        """Store a message the way Antigravity does under brain/<conversation>/.system_generated/messages."""
        messages = self.brain / conversation / ".system_generated" / "messages"
        messages.mkdir(parents=True, exist_ok=True)
        message_id = str(uuid.uuid4())
        stamp = timestamp or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f000Z")
        payload = {
            "id": message_id,
            "recipient": conversation,
            "sender": sender,
            "priority": "MESSAGE_PRIORITY_HIGH",
            "timestamp": stamp,
            "content": content,
        }
        (messages / f"{message_id}.json").write_text(json.dumps(payload), encoding="utf-8")

    def _finished(self, task_id: str, code: int, *, truncated: bool = False) -> None:
        summary = f"Duration: 25s\nCommand exited with code {code}.\n\nCommand output:\nCommand exited with code 0.\r\n"
        if truncated:
            summary = (
                "The tool's output was truncated due to being too long. You can find the full output in a file.\n\n"
                "Here is a preview with the middle of the output truncated:\n" + summary
            )
        self._message(task_id.split("/")[0], task_id, f'Task id "{task_id}" finished with result:\n{summary}')

    def _watched(self, poller: store.WatchPoller, title: str, task: str, codes: tuple[int, ...] | None = None):
        return store.add_item(
            title=title,
            conversation_id=self.CONV,
            watch=f"{self.CONV}/{task}",
            dismiss_on=codes,
            watch_owner=poller.owner_id,
        )

    def _item(self, item_id: str) -> store.WaitingItem | None:
        return next((i for i in store.list_items(all_panes=True) if i.id == item_id), None)

    def test_watched_task_end_clears_or_marks_the_item(self) -> None:
        poller = self._poller()
        listed = self._watched(poller, "Merge PR", "task-1", (0,))
        unlisted = self._watched(poller, "Approve passkey", "task-2", (0, 2))
        any_exit = self._watched(poller, "Wait for deploy", "task-3")
        running = self._watched(poller, "Still running", "task-4")
        answered = self._watched(poller, "Answered first", "task-5")
        store.answer_item(answered.id)
        store.drain_pending_answers(conversation_id=self.CONV)

        self._finished(f"{self.CONV}/task-1", 0)
        self._finished(f"{self.CONV}/task-2", 3, truncated=True)
        self._finished(f"{self.CONV}/task-3", 5)
        self._finished(f"{self.CONV}/task-5", 0)
        self._message(self.CONV, f"{self.CONV}/task-4", "Background command is still running after 600s: sleep 900")
        poller.poll()

        self.assertIsNone(self._item(listed.id))
        self.assertIsNone(self._item(any_exit.id))
        kept = self._item(unlisted.id)
        assert kept is not None
        self.assertEqual((kept.watch_state, kept.watch_exit_code), (store.WATCH_EXITED, 3))
        self.assertEqual(store.watch_status_line(kept), "watch exited 3")
        still = self._item(running.id)
        assert still is not None
        self.assertEqual(still.watch_state, store.WATCH_RUNNING)

        # Nothing is sent on the user's behalf; the agent learns each outcome on its next turn.
        self.assertEqual(store.drain_pending_answers(conversation_id=self.CONV), [])
        self.assertEqual(
            sorted(n.text for n in store.drain_notices(conversation_id=self.CONV)),
            sorted(
                [
                    f'Watch exited with code 0; the item left the "Waiting on you" pane: Merge PR [{listed.id}]',
                    f'Watch exited with code 3; the item stays on the "Waiting on you" pane: Approve passkey [{unlisted.id}]',
                    f'Watch exited with code 5; the item left the "Waiting on you" pane: Wait for deploy [{any_exit.id}]',
                ]
            ),
        )

    def test_canceled_task_stopped_tasks_and_session_end_mark_the_watch_stopped(self) -> None:
        poller = self._poller()
        canceled = self._watched(poller, "Canceled", "task-1")
        restarted = self._watched(poller, "Restarted", "task-2")
        ended = self._watched(poller, "Session end", "task-3")
        self._message(
            self.CONV,
            f"{self.CONV}/task-1",
            f'Task id "{self.CONV}/task-1" was canceled with result:\nTool execution was canceled',
        )
        poller.poll()
        self.assertEqual(self._item(canceled.id).watch_state, store.WATCH_STOPPED)  # type: ignore[union-attr]
        self.assertEqual(self._item(restarted.id).watch_state, store.WATCH_RUNNING)  # type: ignore[union-attr]

        self._message(
            self.CONV,
            "system",
            "[Notice] All your subagents and background tasks have been stopped due to server restart.",
        )
        poller.poll()
        self.assertEqual(self._item(restarted.id).watch_state, store.WATCH_STOPPED)  # type: ignore[union-attr]
        self.assertEqual(self._item(ended.id).watch_state, store.WATCH_STOPPED)  # type: ignore[union-attr]

        late = self._watched(poller, "Session end", "task-4")
        poller.close()
        self.assertEqual(self._item(late.id).watch_state, store.WATCH_STOPPED)  # type: ignore[union-attr]
        self.assertEqual(store.watch_status_line(self._item(late.id)), "watch stopped")  # type: ignore[arg-type]
        self.assertEqual(
            sorted(n.text for n in store.drain_notices(conversation_id=self.CONV)),
            sorted(
                f'Watch stopped before it exited; the item stays on the "Waiting on you" pane: {i.title} [{i.id}]'
                for i in (canceled, restarted, ended, late)
            ),
        )

    def test_watch_status_lines(self) -> None:
        poller = self._poller()
        item = self._watched(poller, "Merge PR", "task-1", (0, 8))
        self.assertEqual(store.watch_status_line(item), "clears itself when its watch exits 0 or 8")
        self.assertEqual(
            store.watch_status_line(self._watched(poller, "X", "task-2")), "clears itself when its watch ends"
        )
        self.assertIsNone(store.watch_status_line(store.add_item(title="Plain")))

    def test_created_line_is_local_time_to_the_minute(self) -> None:
        item = store.add_item(title="Plain")
        self.assertEqual(store.created_line(item), datetime.fromtimestamp(item.created_at).strftime("%Y-%m-%d %H:%M"))
        self.assertIsNone(store.created_line(store.WaitingItem(id="old001", title="Stored without a time")))

    def test_shell_reported_kill_reads_as_stopped_unless_listed(self) -> None:
        poller = self._poller()
        stopped = self._watched(poller, "A", "task-1")
        listed = self._watched(poller, "B", "task-2", (143,))
        ended = store.finish_watch(stopped.id, poller.owner_id, 143)
        assert ended is not None
        self.assertEqual(ended.watch_state, store.WATCH_STOPPED)
        store.finish_watch(listed.id, poller.owner_id, 143)
        self.assertIsNone(self._item(listed.id))
        # Another poller's late report changes nothing.
        self.assertIsNone(store.finish_watch(stopped.id, "other-owner", 0))

    def test_watch_poller_crash_reads_as_stopped(self) -> None:
        ready = self.tmp / "ready"
        script = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(SCRIPTS_DIR)!r})\n"
            "import agy_tasks, store\n"
            "poller = store.WatchPoller(agy_tasks.TaskEnds())\n"
            f"store.add_item(title='Crash', conversation_id='conv-crash', watch='{self.CONV}/task-9', "
            "watch_owner=poller.owner_id)\n"
            f"open({str(ready)!r}, 'w').close()\n"
            "time.sleep(60)\n"
        )
        owner = subprocess.Popen([sys.executable, "-c", script], env=dict(os.environ))
        try:
            self._wait_for(ready.is_file)
            self.assertEqual([i.watch_state for i in store.list_items(conversation_id="conv-crash")], ["running"])
        finally:
            owner.kill()
            owner.wait()
        self.assertEqual([i.watch_state for i in store.list_items(conversation_id="conv-crash")], ["stopped"])
        notices = store.drain_notices(conversation_id="conv-crash")
        self.assertEqual(len(notices), 1)
        self.assertIn("Watch stopped before it exited", notices[0].text)

    def test_mcp_add_with_watch(self) -> None:
        listed = mcp_server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        assert listed is not None
        result = listed["result"]
        assert isinstance(result, dict)
        add_schema = result["tools"][0]["inputSchema"]["properties"]
        self.assertIn("watch", add_schema)
        self.assertIn("dismissOn", add_schema)

        for bad in (
            {"title": "X", "watch": "gh pr checks 42 --watch"},
            {"title": "X", "watch": f"{self.CONV}/task-1", "dismissOn": [300]},
            {"title": "X", "dismissOn": [0]},
        ):
            self.assertTrue(mcp_server.handle_tool_call("add", bad).get("isError"), bad)
        self.assertEqual(store.list_items(all_panes=True), [])

        self._finished(f"{self.CONV}/task-1", 0)
        added = mcp_server.handle_tool_call("add", {"title": "Merge PR", "watch": f"{self.CONV}/task-1", "dismissOn": [0]})
        text = added["content"][0]["text"]  # type: ignore[index]
        self.assertIn(f"watching {self.CONV}/task-1", text)
        self._wait_for(lambda: store.list_items(all_panes=True) == [])

    def test_mcp_server_exit_stops_its_watches(self) -> None:
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "add", "arguments": {"title": "Long watch", "watch": f"{self.CONV}/task-7"}},
            },
        ]
        subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "mcp_server.py")],
            input="\n".join(json.dumps(r) for r in requests) + "\n",
            capture_output=True,
            text=True,
            env=dict(os.environ),
            timeout=20,
            check=True,
        )
        items = store.list_items(all_panes=True)
        self.assertEqual([(i.title, i.watch_state) for i in items], [("Long watch", store.WATCH_STOPPED)])

    def _fake_poller(self, ended: set[str]) -> store.WatchPoller:
        """A poller whose tasks end with exit code 0 once their watch is in `ended`."""
        poller = store.WatchPoller(lambda item: store.WatchEnd(exit_code=0) if item.watch in ended else None)
        self.pollers.append(poller)
        return poller

    def test_poller_carries_on_after_a_failed_poll(self) -> None:
        ended: set[str] = set()
        poller = self._fake_poller(ended)
        item = store.add_item(title="Flaky disk", conversation_id="c", watch="w", watch_owner=poller.owner_id)
        real_save = store._save_unlocked
        failures = [OSError(28, "No space left on device")]

        def flaky_save(path: Path, state: store.StoreState) -> None:
            if failures:
                raise failures.pop()
            real_save(path, state)

        with mock.patch.object(store, "_save_unlocked", flaky_save), self.assertLogs("waiting-on-you", "WARNING"):
            ended.add("w")
            poller.start()
            self._wait_for(lambda: self._item(item.id) is None)
        self.assertEqual(failures, [])

    def test_poller_thread_stops_when_idle_and_starts_again_on_add(self) -> None:
        ended: set[str] = set()
        poller = self._fake_poller(ended)
        for watch in ("first", "second"):
            item = store.add_item(title=watch, conversation_id="c", watch=watch, watch_owner=poller.owner_id)
            poller.start()
            self.assertIsNotNone(poller._thread)
            ended.add(watch)
            self._wait_for(lambda item=item: self._item(item.id) is None and poller._thread is None)

    def test_partly_written_message_is_read_once_complete(self) -> None:
        task = f"{self.CONV}/task-1"
        item = store.add_item(title="X", conversation_id=self.CONV, watch=task, watch_owner="o")
        messages = self.brain / self.CONV / ".system_generated" / "messages"
        messages.mkdir(parents=True)
        payload = json.dumps(
            {"sender": task, "content": f'Task id "{task}" finished with result:\nCommand exited with code 0.\n'}
        )
        ends = agy_tasks.TaskEnds()
        (messages / "m1.json").write_text(payload[: len(payload) // 2], encoding="utf-8")
        self.assertIsNone(ends(item))
        (messages / "m1.json").write_text(payload, encoding="utf-8")
        self.assertEqual(ends(item), store.WatchEnd(exit_code=0))

    def test_pre_invocation_applies_a_task_end_before_the_poller_does(self) -> None:
        poller = self._poller()  # never started: only the hook can see the end
        item = self._watched(poller, "Merge PR", "task-1", (0,))
        self._finished(f"{self.CONV}/task-1", 0)
        out = hook.handle_hook({"hookEventName": "PreInvocation", "conversationId": self.CONV})
        self.assertEqual(
            out,
            {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": f'Watch exited with code 0; the item left the "Waiting on you" pane: Merge PR [{item.id}]'
                        }
                    }
                ]
            },
        )

    def test_new_poller_sweeps_lock_files_of_dead_pollers(self) -> None:
        live = self._poller()
        locks = self.state_file.parent / "watch-owners"
        stale = locks / "deadbeefdeadbeef.lock"
        stale.write_text("", encoding="utf-8")
        newer = self._poller()
        self.assertFalse(stale.exists())
        self.assertEqual(
            sorted(p.name for p in locks.iterdir()), sorted(f"{p.owner_id}.lock" for p in (live, newer))
        )
        # Closing sweeps too, for a poller that died after the last one started.
        stale.write_text("", encoding="utf-8")
        newer.close()
        self.pollers.remove(newer)
        self.assertEqual([p.name for p in locks.iterdir()], [f"{live.owner_id}.lock"])

    def test_pre_invocation_injects_notices_as_system_messages_and_stop_does_not(self) -> None:
        item = store.add_item(title="Ping me", conversation_id="conv-n")
        store.dismiss_item(item.id)
        stop_out = hook.handle_hook(
            {"hookEventName": "Stop", "conversationId": "conv-n", "terminationReason": "NO_TOOL_CALL"}
        )
        self.assertEqual(stop_out, {})
        pre_out = hook.handle_hook({"hookEventName": "PreInvocation", "conversationId": "conv-n"})
        self.assertEqual(
            pre_out,
            {
                "injectSteps": [
                    {
                        "systemMessage": {
                            "systemMessage": f'The user dismissed without answering on the "Waiting on you" pane: Ping me [{item.id}]'
                        }
                    }
                ]
            },
        )
        self.assertEqual(hook.handle_hook({"hookEventName": "PreInvocation", "conversationId": "conv-n"}), {})

    def test_tui_and_cli_show_watch_lines_and_cli_resolve_stays_silent(self) -> None:
        item = store.add_item(
            title="Approve passkey",
            conversation_id="conv-tui",
            watch=f"{self.CONV}/task-3",
            dismiss_on=(0,),
            watch_owner=self._poller().owner_id,
        )
        win = self._run_fake_tui([ord("q")])
        self.assertIn("clears itself when its watch exits 0", win.texts)
        self.assertLess(win.texts.index(store.created_line(item)), win.texts.index("Approve passkey"))

        listed = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "popup.py"), "list", "--all"],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            timeout=10,
            check=True,
        )
        self.assertIn("clears itself when its watch exits 0", listed.stdout)

        resolved = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "popup.py"), "resolve", item.id],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            timeout=10,
            check=True,
        )
        self.assertIn(f"Resolved [{item.id}]", resolved.stdout)
        self.assertEqual(store.drain_notices(conversation_id="conv-tui"), [])

    def test_tui_scrolls_wrapped_lines_and_plain_overflow_without_hitting_footer(self) -> None:
        # 12 logical lines where long URLs wrap to 3 rows each (> avail=17 on 24x80):
        # previously len(body) <= avail clamped shown_scroll to 0 so the options were unreachable.
        long_url = "https://example.com/" + "a" * 150
        detail = "\n".join(f"{i}: {long_url}" for i in range(6))
        store.add_item(
            title="Long wrapped plain item",
            detail=detail,
            options=("Pick one", "Pick two"),
            conversation_id="conv-wrap-scroll",
        )
        win = self._run_fake_tui([ord("q")])
        joined0 = "\n".join(win.texts)
        self.assertIn("↓ more below", joined0)
        self.assertIn("^U/^D: scroll · q: close", joined0)
        self.assertNotIn("q: PgUp/PgDn", joined0)
        self.assertNotIn("[1] Pick one", joined0)

        # Ctrl+D scrolls down to reveal the options at the bottom; Ctrl+U returns to the top.
        win_scrolled = self._run_fake_tui([4, 4, 4, ord("q")])
        joined_scrolled = "\n".join(win_scrolled.texts)
        self.assertIn("[1] Pick one", joined_scrolled)
        self.assertIn("↑ more above", joined_scrolled)

    def test_tui_keyboard_and_sgr_mouse_scroll_and_list_click(self) -> None:
        detail = "\n".join(f"Line {i:02d} body text" for i in range(40))
        first = store.add_item(
            title="First long item",
            detail=detail,
            options=("Accept first", "Skip"),
            conversation_id="conv-scroll-keys",
        )
        # Single-item pane: Down/j/J/Shift+Down/Ctrl+D and SGR wheel down all scroll the body.
        win_single = self._run_fake_tui(
            [
                curses.KEY_DOWN,
                ord("j"),
                ord("J"),
                curses.KEY_SF,
                27,  # raw CSI Shift+Down
                4,  # Ctrl+D
                27,  # SGR wheel down on body row 10
                27,  # SGR wheel down on body row 10
                27,  # SGR wheel down on body row 10
                27,  # SGR wheel down on body row 10
                27,  # SGR wheel down on body row 10
                ord("q"),
            ],
            wch_events=[
                *"[1;2B",
                *"[<65;10;10M",
                *"[<65;10;10M",
                *"[<65;10;10M",
                *"[<65;10;10M",
                *"[<65;10;10M",
            ],
        )
        self.assertIn("[1] Accept first", "\n".join(win_single.texts))

        # Multi-item pane: wheel over body scrolls current item without switching;
        # wheel or left-click over list row switches selection; mouse event during confirm
        # does not dismiss or leak digits to pick an option.
        second = store.add_item(
            title="Second item",
            detail="Short second detail",
            options=("Second opt",),
            conversation_id="conv-scroll-keys",
        )
        win_multi = self._run_fake_tui(
            [
                *([27] * 10),  # SGR wheel down over body (1-based row 12) -> scrolls first item to options
                ord("d"),  # open dismiss confirm
                27,  # stray SGR wheel during confirm -> ignored (does not dismiss or leak digits)
                ord("n"),  # answer no to dismiss
                27,  # SGR left-click on 2nd list row (y=3 -> 1-based row 4) -> selects second item
                ord("1"),  # pick option 1 on second item
                ord("q"),
            ],
            wch_events=[
                *(list("[<65;10;12M") * 10),
                *"[<65;10;12M",
                *"[<0;5;4M",
            ],
        )
        self.assertIn("[1] Accept first", "\n".join(win_multi.texts))
        # First item was NOT dismissed and NOT answered; second item was selected by click and answered.
        self.assertEqual([i.id for i in store.list_items(all_panes=True)], [first.id])
        [pending] = store.drain_pending_answers(conversation_id="conv-scroll-keys")
        self.assertIn(second.id, pending.text)
        self.assertIn('picked "Second opt"', pending.text)

    def test_pty_alternate_scroll_keeps_mouse_reporting_off_and_scrolls_body(self) -> None:
        detail = "\n\n".join(f"Paragraph {i}: details for scrolling check." for i in range(25))
        store.add_item(
            title="Long PTY scroll item",
            detail=detail,
            options=("Approve B3", "Hold"),
            markdown=True,
            conversation_id="conv-pty-scroll",
        )
        master_fd, slave_fd = pty.openpty()
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 90, 0, 0))
        env = dict(os.environ)
        env["TERM"] = "xterm-256color"
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS_DIR / "popup.py")],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            close_fds=True,
        )
        os.close(slave_fd)
        initial = bytearray()
        after_scroll = bytearray()
        after_exit = bytearray()

        def drain(buf: bytearray, wait_s: float) -> None:
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                ready, _, _ = select.select([master_fd], [], [], 0.05)
                if not ready:
                    continue
                try:
                    chunk = os.read(master_fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)

        try:
            drain(initial, 0.5)
            # Alternate scroll (?1007h) translates wheel down to Down arrows, and Ctrl+D jumps half-page.
            os.write(master_fd, b"\x04" * 6)
            drain(after_scroll, 0.4)
            os.write(master_fd, b"q")
            drain(after_exit, 0.4)
            rc = proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            os.close(master_fd)

        self.assertEqual(rc, 0)
        init_text = initial.decode("utf-8", errors="replace")
        scroll_text = after_scroll.decode("utf-8", errors="replace")
        exit_text = after_exit.decode("utf-8", errors="replace")
        self.assertIn("\x1b[?1007h", init_text)
        self.assertNotIn("\x1b[?1000h", init_text)
        self.assertIn("more below", init_text)
        self.assertNotIn("[1] Approve B3", init_text)
        self.assertIn("[1] Approve B3", scroll_text)
        self.assertIn("\x1b[?1007l", exit_text)

    def test_tui_idle_poll_skips_redundant_redraws_until_state_or_size_changes(self) -> None:
        store.add_item(
            title="Idle redraw check",
            detail="See https://example.com/pr/42 for details.",
            conversation_id="conv-idle-redraw",
        )
        draw_calls = 0
        real_draw = popup._draw_tui

        def counting_draw(*args: object, **kwargs: object) -> int:
            nonlocal draw_calls
            draw_calls += 1
            return real_draw(*args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(popup, "_draw_tui", side_effect=counting_draw):
            self._run_fake_tui([-1, -1, -1, curses.KEY_RESIZE, -1, ord("q")])

        # Initial draw + one redraw after KEY_RESIZE; idle -1 polls must not redraw.
        self.assertEqual(draw_calls, 2)

    def test_pty_idle_popup_with_links_emits_zero_bytes_between_polls(self) -> None:
        store.add_item(
            title="Link item idle quiet check",
            detail="Open https://example.com/builds/123 or [docs](https://example.com/docs).",
            markdown=True,
            conversation_id="conv-pty-idle-quiet",
        )
        master_fd, slave_fd = pty.openpty()
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 90, 0, 0))
        env = dict(os.environ)
        env["TERM"] = "xterm-256color"
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS_DIR / "popup.py")],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            close_fds=True,
        )
        os.close(slave_fd)
        initial = bytearray()
        during_idle = bytearray()

        def drain(buf: bytearray, wait_s: float) -> None:
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                ready, _, _ = select.select([master_fd], [], [], 0.05)
                if not ready:
                    continue
                try:
                    chunk = os.read(master_fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                buf.extend(chunk)

        try:
            drain(initial, 0.5)
            # Wait across >2 timeout(500) ticks with no input or store mutations.
            drain(during_idle, 1.3)
            os.write(master_fd, b"q")
            after_exit = bytearray()
            drain(after_exit, 0.4)
            rc = proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            os.close(master_fd)

        self.assertEqual(rc, 0)

        self.assertIn("https://example.com/builds/123", initial.decode("utf-8", errors="replace"))
        self.assertEqual(
            during_idle,
            bytearray(),
            "idle waiting-on-you popup must not emit PTY redraw bytes every 500ms",
        )

    def test_tui_key_mouse_drains_sgr_tail_in_list_confirm_and_prompt(self) -> None:
        # On Linux ncurses 6.4+ (kmous=\E[<), keypad mode returns KEY_MOUSE and leaves
        # "65;15;12M" in the buffer. It must scroll in list view and drain cleanly in
        # dismiss confirm and note prompt without leaking digits as option picks or note text.
        detail = "\n".join(f"Row {i:02d}" for i in range(30))
        item = store.add_item(
            title="Linux KEY_MOUSE item",
            detail=detail,
            options=("Opt one", "Opt two"),
            conversation_id="conv-key-mouse",
        )
        win = self._run_fake_tui(
            [
                *([curses.KEY_MOUSE] * 6),  # scroll down to options
                ord("d"),
                curses.KEY_MOUSE,  # wheel during confirm -> drained, stays on confirm
                ord("n"),
                ord("n"),  # open note prompt; wheel mid-typing must not inject "65;15;12M"
                ord("q"),
            ],
            wch_events=[
                *(list("65;15;12M") * 6),
                *"65;15;12M",
                *"hi",
                curses.KEY_MOUSE,
                *"65;15;12M",
                *"!",
                "\r",
            ],
        )
        self.assertIn("[1] Opt one", "\n".join(win.texts))
        self.assertEqual(store.load_drafts(), {item.id: (("hi!",), ())})
        self.assertEqual([i.id for i in store.list_items(all_panes=True)], [item.id])

    def test_shared_agy_server_binds_woy_calls_and_hooks_to_caller_not_server_env(self) -> None:
        # Pane w12:p1F (conv-server) started `agy server`, so the shared server & MCP process
        # carry HERDR_PANE_ID=w12:p1F and ANTIGRAVITY_CONVERSATION_ID=conv-server.
        store.record_pane_session("w12:p1F", "conv-server", "/tmp/server")
        # Pane w3T:p8 (conv-mgr) renders its statusline in its own client TUI process.
        os.environ["HERDR_PANE_ID"] = "w3T:p8"
        statusline.render_statusline({"conversation_id": "conv-mgr", "cwd": "/tmp/mgr"})

        # Now simulate shared agy server environment (inherited from w12:p1F).
        os.environ["HERDR_PANE_ID"] = "w12:p1F"
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "conv-server"

        # Pane w3T:p8 calls woy add via PreToolUse + shared mcp_server.
        pre = hook.handle_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-mgr",
                "cwd": "/tmp/mgr",
                "toolCall": {
                    "id": "toolu_1",
                    "name": "waiting-on-you_woy__add",
                    "args": {"title": "Run ashburn_upgrade"},
                },
            }
        )
        self.assertEqual(pre, {"decision": "allow"})
        added = mcp_server.handle_tool_call("add", {"title": "Run ashburn_upgrade"})
        self.assertNotIn("isError", added)

        # Item must bind to w3T:p8 / conv-mgr / /tmp/mgr, NOT w12:p1F / conv-server.
        [item] = store.list_items(all_panes=True)
        self.assertEqual(item.pane_id, "w3T:p8")
        self.assertEqual(item.conversation_id, "conv-mgr")
        self.assertEqual(item.cwd, "/tmp/mgr")

        # Server's own paneSessions entry for w12:p1F must not have been overwritten.
        raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(raw["paneSessions"]["w12:p1F"]["conversationId"], "conv-server")
        self.assertEqual(raw["paneSessions"]["w3T:p8"]["conversationId"], "conv-mgr")

        # Shared-server `list` for conv-mgr sees its item; for conv-server sees nothing.
        hook.handle_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-mgr",
                "cwd": "/tmp/mgr",
                "toolCall": {"id": "toolu_2", "name": "waiting-on-you_woy__list", "args": {}},
            }
        )
        listed_mgr = mcp_server.handle_tool_call("list", {})
        self.assertIn("Run ashburn_upgrade", str(listed_mgr))

        hook.handle_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-server",
                "cwd": "/tmp/server",
                "toolCall": {"id": "toolu_3", "name": "waiting-on-you_woy__list", "args": {}},
            }
        )
        listed_srv = mcp_server.handle_tool_call("list", {})
        self.assertIn("Nothing waiting on you.", str(listed_srv))

        # Answering conv-server's item must NOT drain into conv-mgr's PreInvocation.
        srv_item = store.add_item(title="Server task", pane_id="w12:p1F", conversation_id="conv-server")
        store.answer_item(srv_item.id)
        self.assertEqual(
            hook.handle_hook({"hookEventName": "PreInvocation", "conversationId": "conv-mgr", "cwd": "/tmp/mgr"}),
            {},
        )
        # And conv-server still receives its own answer.
        srv_pre = hook.handle_hook(
            {"hookEventName": "PreInvocation", "conversationId": "conv-server", "cwd": "/tmp/server"}
        )
        self.assertIn("Server task", str(srv_pre))

        # Shared-server `resolve` from conv-server cannot remove conv-mgr's item; conv-mgr can.
        hook.handle_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-server",
                "cwd": "/tmp/server",
                "toolCall": {"id": "toolu_4", "name": "waiting-on-you_woy__resolve", "args": {"id": item.id}},
            }
        )
        self.assertTrue(mcp_server.handle_tool_call("resolve", {"id": item.id}).get("isError"))

        hook.handle_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-mgr",
                "cwd": "/tmp/mgr",
                "toolCall": {"id": "toolu_5", "name": "waiting-on-you_woy__resolve", "args": {"id": item.id}},
            }
        )
        self.assertNotIn("isError", mcp_server.handle_tool_call("resolve", {"id": item.id}))
        self.assertEqual(store.list_items(all_panes=True), [])

    def test_shared_agy_server_ignores_poisoned_herdr_agent_session_on_server_pane(self) -> None:
        # w12:p1F hosts conv-server; w3T:p8 hosts conv-mgr (recorded via statusline).
        store.record_pane_session("w12:p1F", "conv-server", "/tmp/server")
        os.environ["HERDR_PANE_ID"] = "w3T:p8"
        statusline.render_statusline({"conversation_id": "conv-mgr", "cwd": "/tmp/mgr"})
        mgr_item = store.add_item(title="Staging smoke", pane_id="w3T:p8", conversation_id="conv-mgr")

        # Shared `agy server` inherited HERDR_PANE_ID=w12:p1F, so herdr's own antigravity_cli hook
        # poisoned herdr's agent_session on w12:p1F to report conv-mgr.
        os.environ["HERDR_PANE_ID"] = "w12:p1F"
        poisoned_agents = [
            {"pane_id": "w12:p1F", "agent_session": {"value": "conv-mgr"}},
            {"pane_id": "w3T:p8"},
        ]
        with (
            mock.patch.object(store, "live_pane_conversation", return_value="conv-mgr"),
            mock.patch.object(store, "_herdr_live_agents", return_value=poisoned_agents),
        ):
            # Hooks for conv-mgr must still resolve to w3T:p8 and NOT rewrite mgr_item to w12:p1F.
            self.assertEqual(
                store.resolve_pane_for_conversation("conv-mgr", env_pane="w12:p1F"),
                "w3T:p8",
            )
            hook.handle_hook({"hookEventName": "PreInvocation", "conversationId": "conv-mgr", "cwd": "/tmp/mgr"})
            [still_mgr] = store.list_items(all_panes=True)
            self.assertEqual(still_mgr.id, mgr_item.id)
            self.assertEqual(still_mgr.pane_id, "w3T:p8")
            # And opening the popup on w12:p1F must still identify conv-server, not conv-mgr.
            self.assertEqual(store._herdr_pane_conversation_id("w12:p1F"), "conv-server")

    def test_lazy_call_mcp_tool_pre_tool_use_binds_shared_server_and_ignores_other_servers(self) -> None:
        store.record_pane_session("w12:p1F", "conv-server", "/tmp/server")
        os.environ["HERDR_PANE_ID"] = "w3T:p8"
        statusline.render_statusline({"conversation_id": "conv-mgr", "cwd": "/tmp/mgr"})

        # Simulate shared agy server environment inherited from w12:p1F.
        os.environ["HERDR_PANE_ID"] = "w12:p1F"
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "conv-server"

        # Non-woy call_mcp_tool calls must be ignored without writing pendingToolCalls.
        other_pre = hook.handle_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-mgr",
                "cwd": "/tmp/mgr",
                "toolCall": {
                    "id": "call_other",
                    "name": "call_mcp_tool",
                    "args": {"ServerName": "twitter", "ToolName": "get_stats", "Arguments": {}},
                },
            }
        )
        self.assertEqual(other_pre, {"decision": "allow"})
        self.assertIsNone(store.pop_pending_tool_call("list", ""))

        # Antigravity lazy MCP wrapper shape: call_mcp_tool with ServerName/ToolName/Arguments.
        add_pre = hook.handle_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-mgr",
                "cwd": "/tmp/mgr",
                "toolCall": {
                    "id": "call_add",
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "waiting-on-you_woy",
                        "ToolName": "add",
                        "Arguments": {"title": "Approve staging DNS"},
                    },
                },
            }
        )
        self.assertEqual(add_pre, {"decision": "allow"})
        added = mcp_server.handle_tool_call("add", {"title": "Approve staging DNS"})
        self.assertNotIn("isError", added)

        [item] = store.list_items(all_panes=True)
        self.assertEqual(item.pane_id, "w3T:p8")
        self.assertEqual(item.conversation_id, "conv-mgr")
        self.assertEqual(item.cwd, "/tmp/mgr")

        # Verify resolve works with call_mcp_tool too.
        hook.handle_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-mgr",
                "cwd": "/tmp/mgr",
                "toolCall": {
                    "id": "call_resolve",
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "waiting-on-you_woy",
                        "ToolName": "resolve",
                        "Arguments": {"id": item.id},
                    },
                },
            }
        )
        self.assertNotIn("isError", mcp_server.handle_tool_call("resolve", {"id": item.id}))
        self.assertEqual(store.list_items(all_panes=True), [])

    def test_moved_pane_resolves_reconciles_and_never_re_poisons_state(self) -> None:
        # Before the move, conv-moved lived on w3P:p11 and created an open item.
        store.record_pane_session("w3P:p11", "conv-moved", "/tmp/plaine")
        moved_item = store.add_item(
            title="Prune unused web deps",
            pane_id="w3P:p11",
            conversation_id="conv-moved",
            cwd="/tmp/plaine",
            use_environment=False,
        )
        # Meanwhile w5F:p4 previously hosted an older conversation, and w12:p9 is a dead pane.
        store.record_pane_session("w5F:p4", "conv-older", "/tmp/plaine")
        store.record_pane_session("w12:p9", "conv-dead", "/tmp/old")
        # Also include a Claude pane with its own badge (must never be cleared by shared-store reconcile)
        # and an agy pane with a ghost badge (must be cleared).
        live_agents = [
            {
                "pane_id": "w5F:p4",
                "agent": "agy",
                "agent_session": {"value": "conv-moved"},
                "cwd": "/tmp/plaine",
                "tokens": {"waiting_on_you": "1"},
            },
            {
                "pane_id": "w9:p1",
                "agent": "agy",
                "agent_session": {"value": "conv-ghost"},
                "tokens": {"waiting_on_you": "2"},
            },
            {
                "pane_id": "w9:p2",
                "agent": "claude",
                "agent_session": {"value": "conv-claude"},
                "tokens": {"waiting_on_you": "1"},
            },
        ]

        # Shell in the moved pane still carries its pre-move dead HERDR_PANE_ID=w3P:p11.
        os.environ["HERDR_PANE_ID"] = "w3P:p11"
        with (
            mock.patch.object(store, "_herdr_live_agents", return_value=live_agents),
            mock.patch.object(store, "live_pane_conversation", return_value="conv-moved"),
        ):
            # Dead pre-move pane must not win over the live pane or steal conv-moved in popup lookup.
            self.assertEqual(
                store.resolve_pane_for_conversation("conv-moved", env_pane="w3P:p11"),
                "w5F:p4",
            )
            self.assertEqual(store._herdr_pane_conversation_id("w5F:p4"), "conv-moved")

            # Statusline render in the moved pane resolves to w5F:p4 and migrates the item, never re-adding w3P:p11.
            line = statusline.render_statusline({"conversation_id": "conv-moved", "cwd": "/tmp/plaine"})
            self.assertIn("Prune unused web deps", line)
            [after_sl] = store.list_items(all_panes=True)
            self.assertEqual(after_sl.id, moved_item.id)
            self.assertEqual(after_sl.pane_id, "w5F:p4")

        # Reset item back to dead w3P:p11 and test full reconcile_herdr_state() directly.
        store.record_pane_session("w3P:p11", "conv-moved", "/tmp/plaine")
        store.record_pane_session("w5F:p4", "conv-older", "/tmp/plaine")
        synced: list[tuple[str | None, int]] = []
        with (
            mock.patch.object(store, "_herdr_live_agents", return_value=live_agents),
            mock.patch.object(store, "sync_herdr_pane", side_effect=lambda p, c: synced.append((p, c))),
        ):
            stats = store.reconcile_herdr_state()
        self.assertEqual(stats["pruned_sessions"], 2)  # w3P:p11 and w12:p9
        self.assertEqual(stats["migrated_items"], 1)
        self.assertEqual(stats["synced_panes"], 1)  # w9:p1 ghost cleared; w5F:p4 already 1; claude untouched
        self.assertEqual(synced, [("w9:p1", 0)])

        raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertNotIn("w3P:p11", raw["paneSessions"])
        self.assertNotIn("w12:p9", raw["paneSessions"])
        self.assertEqual(raw["paneSessions"]["w5F:p4"]["conversationId"], "conv-moved")
        [reconciled] = store.list_items(all_panes=True)
        self.assertEqual(reconciled.pane_id, "w5F:p4")

    def test_tui_all_panes_cycles_live_then_closed_detached(self) -> None:
        live_item = store.add_item(
            title="Live pane ask",
            pane_id="w2:p1",
            conversation_id="conv-live",
            use_environment=False,
        )
        detached_item = store.add_item(
            title="Detached old ask",
            pane_id=None,
            conversation_id="conv-detached",
            use_environment=False,
        )
        closed_item = store.add_item(
            title="Closed pane ask",
            pane_id="w9:p9",
            conversation_id="conv-closed",
            use_environment=False,
        )
        live_agents = [
            {"pane_id": "w1:p1", "agent": "agy", "agent_session": {"value": "conv-here"}},
            {"pane_id": "w2:p1", "agent": "agy", "agent_session": {"value": "conv-live"}},
        ]
        snapshots: list[str] = []

        class RecordingWindow(_FakeWindow):
            def erase(self) -> None:
                self.texts.clear()

            def getmaxyx(self) -> tuple[int, int]:
                return (24, 100)

            def refresh(self) -> None:
                snapshots.append("\n".join(self.texts))

        # Press 'a' (pane -> live), 'a' (live -> all incl. closed/detached), 'a' (all -> pane), 'q' (quit).
        win = RecordingWindow([ord("a"), ord("a"), ord("a"), ord("q")])
        with (
            mock.patch.object(curses, "curs_set"),
            mock.patch.object(curses, "use_default_colors"),
            mock.patch.object(curses, "has_colors", return_value=False),
            mock.patch.object(curses, "color_pair", return_value=0),
            mock.patch.object(store, "_herdr_live_agents", return_value=live_agents),
            mock.patch.object(store, "current_herdr_pane", return_value=("w1:p1", "conv-here")),
        ):
            popup._run_tui(win, initial_all=False)  # type: ignore[arg-type]

        # Frame 0: empty current pane with live + closed/detached hint.
        self.assertIn("1 open in live panes (+2 closed/detached)", snapshots[0])
        # Frame 1 (1st 'a'): All live panes — shows live_item ONLY, hides detached/closed.
        self.assertIn("All live panes", snapshots[1])
        self.assertIn(live_item.title, snapshots[1])
        self.assertNotIn(detached_item.title, snapshots[1])
        self.assertNotIn(closed_item.title, snapshots[1])
        # Frame 2 (2nd 'a'): All incl. closed/detached — shows all three with tags.
        self.assertIn("All panes incl. closed/detached", snapshots[2])
        self.assertIn(live_item.title, snapshots[2])
        self.assertIn(detached_item.title, snapshots[2])
        self.assertIn("[detached]", snapshots[2])
        self.assertIn(closed_item.title, snapshots[2])
        self.assertIn("[closed pane]", snapshots[2])
        # Frame 3 (3rd 'a'): back to current pane.
        self.assertIn("Pane w1:p1", snapshots[3])

    def test_canonical_herdr_pane_resolves_moved_pane_even_when_agent_session_flipped(self) -> None:
        # Item still carries pre-move pane w3P:p11; paneSessions["w3P:p11"] was already pruned;
        # live w5F:p4 currently has agent_session flipped to an unrelated subagent ID.
        moved_item = store.add_item(
            title="Moved pane item",
            pane_id="w3P:p11",
            conversation_id="conv-root",
            use_environment=False,
        )
        live_agents = [
            {
                "pane_id": "w5F:p4",
                "agent": "agy",
                "agent_session": {"value": "conv-sub-other"},
                "tokens": {"waiting_on_you": "1"},
            },
        ]

        def fake_canonical(pane_id: str | None) -> str | None:
            if pane_id == "w3P:p11":
                return "w5F:p4"
            if pane_id == "w99:p99":
                return None
            return pane_id

        with (
            mock.patch.object(store, "_herdr_live_agents", return_value=live_agents),
            mock.patch.object(store, "canonical_herdr_pane", side_effect=fake_canonical),
            mock.patch.object(store, "live_pane_conversation", return_value="conv-root"),
        ):
            self.assertEqual(store.resolve_client_pane("conv-root", env_pane="w3P:p11"), "w5F:p4")
            self.assertEqual(
                store.resolve_pane_for_conversation("conv-root", env_pane="w3P:p11"),
                "w5F:p4",
            )
            stats = store.reconcile_herdr_state()
        self.assertEqual(stats["migrated_items"], 1)
        [reconciled] = store.list_items(all_panes=True)
        self.assertEqual(reconciled.id, moved_item.id)
        self.assertEqual(reconciled.pane_id, "w5F:p4")

        # Also exercise canonical_herdr_pane's subprocess JSON parsing directly.
        def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
            if cmd[-1] == "w3P:p11":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=json.dumps({"result": {"pane": {"pane_id": "w5F:p4"}}}), stderr=""
                )
            return subprocess.CompletedProcess(
                cmd, 1, stdout=json.dumps({"error": {"code": "pane_not_found"}}), stderr=""
            )

        with (
            mock.patch.object(store, "_herdr_bin", return_value="/usr/local/bin/herdr"),
            mock.patch.object(subprocess, "run", side_effect=fake_run),
        ):
            self.assertEqual(store.canonical_herdr_pane("w3P:p11"), "w5F:p4")
            self.assertIsNone(store.canonical_herdr_pane("w99:p99"))

    def test_subagent_hooks_preserve_root_pane_session_and_normalize_live_conv(self) -> None:
        import sqlite3

        db_path = Path(self.tmpdir.name) / "conversation_summaries.db"
        conn = sqlite3.connect(db_path)
        conn.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, parent_conversation_id TEXT)"
        )
        conn.execute("INSERT INTO conversation_summaries VALUES ('conv-root', '')")
        conn.execute("INSERT INTO conversation_summaries VALUES ('conv-sub', 'conv-root')")
        conn.execute("INSERT INTO conversation_summaries VALUES ('conv-grandchild', 'conv-sub')")
        conn.commit()
        conn.close()

        with mock.patch.dict(os.environ, {"WAITING_ON_YOU_AGY_DB": str(db_path)}):
            self.assertEqual(store.agy_root_conversation_id("conv-grandchild"), "conv-root")
            self.assertTrue(store.is_agy_subagent("conv-sub"))
            self.assertFalse(store.is_agy_subagent("conv-root"))

            store.record_pane_session("w5F:p4", "conv-root", "/tmp/plaine")
            os.environ["HERDR_PANE_ID"] = "w5F:p4"
            hook.handle_hook({"hookEventName": "SessionStart", "conversationId": "conv-sub", "cwd": "/tmp/plaine"})
            hook.handle_hook({"hookEventName": "PreInvocation", "conversationId": "conv-sub", "cwd": "/tmp/plaine"})

            raw = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.assertEqual(raw["paneSessions"]["w5F:p4"]["conversationId"], "conv-root")

            # live_pane_conversation normalizes a subagent agent_session back to its root conversation.
            with mock.patch.object(
                store,
                "_herdr_pane_agent",
                return_value={"pane_id": "w5F:p4", "agent_session": {"value": "conv-sub"}},
            ):
                self.assertEqual(store.live_pane_conversation("w5F:p4"), "conv-root")

            # reconcile_herdr_state heals a paneSessions entry that was previously overwritten by a subagent.
            store.record_pane_session("w5F:p4", "conv-sub", "/tmp/plaine")
            live_agents = [
                {"pane_id": "w5F:p4", "agent": "agy", "agent_session": {"value": "conv-sub"}},
            ]
            with mock.patch.object(store, "_herdr_live_agents", return_value=live_agents):
                store.reconcile_herdr_state()
            healed = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.assertEqual(healed["paneSessions"]["w5F:p4"]["conversationId"], "conv-root")

    def test_cross_session_pane_id_isolation_reconcile_shared_server_self_heal_and_wake(self) -> None:
        # Both `default` and named session `ops` have a pane `wV:p1`.
        default_sock = self.tmp / "herdr" / "herdr.sock"
        ops_sock = self.tmp / "herdr" / "sessions" / "ops" / "herdr.sock"
        default_sock.parent.mkdir(parents=True, exist_ok=True)
        ops_sock.parent.mkdir(parents=True, exist_ok=True)
        default_sock.write_text("", encoding="utf-8")
        ops_sock.write_text("", encoding="utf-8")

        self.assertEqual(store.current_herdr_session({"HERDR_SOCKET_PATH": str(default_sock)}), "default")
        self.assertEqual(store.current_herdr_session({"HERDR_SOCKET_PATH": str(ops_sock)}), "ops")
        self.assertEqual(
            store.current_herdr_session({"HERDR_SESSION": "ops", "HERDR_SOCKET_PATH": str(default_sock)}),
            "ops",
        )

        # Legacy unnamespaced item on `wV:p1` from `default` session (`conv-default`, closed in `default`).
        legacy = store.add_item(
            title="Legacy default item",
            pane_id="wV:p1",
            conversation_id="conv-default",
            use_environment=False,
        )
        self.assertIsNone(legacy.herdr_session)

        herdr_log = self.tmp / "herdr-multi.log"
        send_log = self.tmp / "send-multi.log"
        screen_file = self.tmp / "ops-screen.txt"
        screen_file.write_text(self._AGY_EMPTY_SCREEN, encoding="utf-8")
        fake_bin = self.tmp / "multi-bin"
        fake_bin.mkdir(exist_ok=True)
        fake_herdr = fake_bin / "herdr"
        fake_herdr.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{herdr_log}"\n'
            'sess="default"\n'
            'if [[ "$1" == "--session" ]]; then sess="$2"; shift 2; fi\n'
            'if [[ "$1 $2" == "session list" ]]; then\n'
            '  echo \'{"sessions":[{"name":"default","running":true},{"name":"ops","running":true}]}\'\n'
            "  exit 0\n"
            "fi\n"
            'if [[ "$1 $2" == "agent list" ]]; then\n'
            '  if [[ "$sess" == "ops" ]]; then\n'
            '    echo \'{"result":{"agents":[{"pane_id":"wV:p1","agent":"agy","agent_status":"idle","agent_session":{"value":"conv-ops"}}]}}\'\n'
            "  else\n"
            '    echo \'{"result":{"agents":[{"pane_id":"w12:p1F","agent":"agy","agent_status":"idle","agent_session":{"value":"conv-srv"}}]}}\'\n'
            "  fi\n"
            "  exit 0\n"
            "fi\n"
            'if [[ "$1 $2" == "pane get" ]]; then\n'
            '  if [[ "$sess" == "ops" && "$3" == "wV:p1" ]]; then\n'
            '    echo \'{"result":{"pane":{"pane_id":"wV:p1"}}}\'\n'
            "    exit 0\n"
            "  fi\n"
            '  if [[ "$sess" == "default" && "$3" == "w12:p1F" ]]; then\n'
            '    echo \'{"result":{"pane":{"pane_id":"w12:p1F"}}}\'\n'
            "    exit 0\n"
            "  fi\n"
            '  echo \'{"error":{"code":"pane_not_found"}}\'\n'
            "  exit 1\n"
            "fi\n"
            'if [[ "$1 $2" == "agent get" ]]; then\n'
            '  if [[ "$sess" == "ops" && "$3" == "wV:p1" ]]; then\n'
            '    echo \'{"result":{"agent":{"pane_id":"wV:p1","agent":"agy","agent_status":"idle","agent_session":{"value":"conv-ops"}}}}\'\n'
            "    exit 0\n"
            "  fi\n"
            "  exit 1\n"
            "fi\n"
            'if [[ "$1 $2" == "agent read" && "$sess" == "ops" && "$3" == "wV:p1" ]]; then\n'
            f'  cat "{screen_file}"\n'
            "  exit 0\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_send = fake_bin / "herdr-send"
        fake_send.write_text(
            "#!/usr/bin/env bash\n"
            f'printf "%s\\n" "$*" >> "{send_log}"\n'
            'if [[ "$1" != "--session" || "$2" != "ops" ]]; then\n'
            '  echo \'{"error":{"code":"agent_not_found","message":"agent target wV:p1 not found"}}\' >&2\n'
            "  exit 1\n"
            "fi\n"
            "exit 0\n",
            encoding="utf-8",
        )
        fake_herdr.chmod(0o755)
        fake_send.chmod(0o755)
        os.environ.pop("WAITING_ON_YOU_SKIP_HERDR", None)
        os.environ["HERDR_BIN_PATH"] = str(fake_herdr)
        os.environ["PATH"] = f"{fake_bin}:{os.environ.get('PATH', '')}"

        # Client TUI in `ops` renders statusline on `wV:p1`: must NOT see `default`'s legacy `wV:p1` item,
        # and must clear any stale token on `--session ops`.
        os.environ["HERDR_PANE_ID"] = "wV:p1"
        os.environ["HERDR_SOCKET_PATH"] = str(ops_sock)
        os.environ["HERDR_MANAGER_SESSION"] = "default"
        self.assertEqual(statusline.render_statusline({"conversation_id": "conv-ops", "cwd": "/tmp/ops"}), "")
        self.assertIn(
            "--session ops pane report-metadata wV:p1 --source waiting-on-you --clear-token waiting_on_you",
            herdr_log.read_text(encoding="utf-8").splitlines(),
        )

        # Shared `agy server` inherited `default` socket & `w12:p1F`, while caller is `conv-ops` in `ops`.
        os.environ["HERDR_PANE_ID"] = "w12:p1F"
        os.environ["HERDR_SOCKET_PATH"] = str(default_sock)
        store.record_pane_session("w12:p1F", "conv-srv", "/tmp/srv", herdr_session="default")
        hook.handle_hook(
            {
                "hookEventName": "PreToolUse",
                "conversationId": "conv-ops",
                "cwd": "/tmp/ops",
                "toolCall": {
                    "id": "call_ops_add",
                    "name": "call_mcp_tool",
                    "args": {
                        "ServerName": "waiting-on-you_woy",
                        "ToolName": "add",
                        "Arguments": {"title": "Ops approval"},
                    },
                },
            }
        )
        added = mcp_server.handle_tool_call("add", {"title": "Ops approval"})
        self.assertNotIn("isError", added)

        # Running reconcile from `default` must NOT prune `ops/wV:p1` or migrate `Legacy default item` onto `ops`.
        store.reconcile_herdr_state()
        raw_after_reconcile = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertIn("ops/wV:p1", raw_after_reconcile["paneSessions"])
        self.assertIn("w12:p1F", raw_after_reconcile["paneSessions"])

        ops_items = store.list_items(pane_id="wV:p1", conversation_id="conv-ops", herdr_session="ops")
        self.assertEqual([i.title for i in ops_items], ["Ops approval"])
        self.assertEqual(ops_items[0].herdr_session, "ops")
        self.assertIn(
            "--session ops pane report-metadata wV:p1 --source waiting-on-you --token waiting_on_you=1",
            herdr_log.read_text(encoding="utf-8").splitlines(),
        )

        # Popup opened via prefix+y in `ops` sees `Ops approval` in pane view, `Ops approval (ops:wV:p1)` in live
        # view (hiding closed `default:wV:p1`), and marks `Legacy default item (wV:p1) [closed pane]` in all view.
        os.environ["HERDR_ACTIVE_PANE_ID"] = "wV:p1"
        os.environ["HERDR_SOCKET_PATH"] = str(ops_sock)
        win_pane = self._run_fake_tui([ord("a"), ord("a"), ord("q")])
        joined_all = "\n".join(win_pane.texts)
        self.assertIn("(ops:wV:p1)", joined_all)
        self.assertIn("Legacy default item (wV:p1) [closed pane]", joined_all)

        # Answering `Ops approval` while `HERDR_MANAGER_SESSION=default` passes `--session ops` to herdr-send.
        _target, _msg, mode = store.answer_item(ops_items[0].id)
        self.assertEqual(mode, "sent")
        self.assertTrue(send_log.read_text(encoding="utf-8").startswith("--session ops wV:p1 "))

        # Self-healing: simulate an older in-memory MCP process writing an item for `conv-ops` without herdrSession.
        raw = json.loads(self.state_file.read_text(encoding="utf-8"))
        raw["items"].append(
            {
                "id": "oldmcp",
                "title": "Unstamped ops item",
                "createdAt": time.time(),
                "paneId": "wV:p1",
                "conversationId": "conv-ops",
                "cwd": "/tmp/ops",
            }
        )
        self.state_file.write_text(json.dumps(raw), encoding="utf-8")
        herdr_log.write_text("", encoding="utf-8")
        os.environ["HERDR_PANE_ID"] = "wV:p1"
        os.environ["HERDR_SOCKET_PATH"] = str(ops_sock)
        rendered = statusline.render_statusline({"conversation_id": "conv-ops", "cwd": "/tmp/ops"})
        self.assertIn("1 waiting on you", rendered)
        self.assertIn("Unstamped ops item", rendered)
        healed = next(i for i in store.list_items(all_panes=True) if i.id == "oldmcp")
        self.assertEqual(healed.herdr_session, "ops")
        self.assertIn(
            "--session ops pane report-metadata wV:p1 --source waiting-on-you --token waiting_on_you=1",
            herdr_log.read_text(encoding="utf-8").splitlines(),
        )

    def test_subagent_transcript_fallback_resolves_root_without_sqlite_db(self) -> None:
        sub_id = "sub-conv-transcript-only"
        sub_logs = self.brain / sub_id / ".system_generated" / "logs"
        sub_logs.mkdir(parents=True, exist_ok=True)
        (sub_logs / "transcript.jsonl").write_text(
            json.dumps(
                {
                    "step_index": 0,
                    "source": "SYSTEM",
                    "type": "SYSTEM_MESSAGE",
                    "content": "[Message] timestamp=2026-12-28T00:00:00Z sender=conv-parent priority=MESSAGE_PRIORITY_HIGH content=run",
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.assertEqual(store.agy_root_conversation_id(sub_id), "conv-parent")
        self.assertTrue(store.is_agy_subagent(sub_id))

    def test_statusline_does_not_block_when_state_lock_is_held(self) -> None:
        store.add_item(
            title="Approve deploy",
            pane_id="w1:p1",
            conversation_id="conv-lock",
            use_environment=False,
        )
        lock_path = self.state_file.with_suffix(self.state_file.suffix + ".lock")
        payload = {"conversation_id": "conv-lock", "cwd": "/tmp/lock"}
        with lock_path.open("a+", encoding="utf-8") as lock_file:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
            try:
                start = time.monotonic()
                rendered = statusline.render_statusline(payload)
                elapsed = time.monotonic() - start
                self.assertLess(elapsed, 0.5)
                self.assertIn("1 waiting on you", rendered)

                sub_start = time.monotonic()
                proc = subprocess.run(
                    [sys.executable, str(SCRIPTS_DIR / "statusline.py")],
                    input=json.dumps(payload),
                    capture_output=True,
                    text=True,
                    timeout=1.0,
                    check=False,
                )
                sub_elapsed = time.monotonic() - sub_start
                self.assertEqual(proc.returncode, 0)
                self.assertLess(sub_elapsed, 0.5)
                self.assertIn("1 waiting on you", proc.stdout)
            finally:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

    def test_reconcile_herdr_state_does_not_hold_state_lock_during_herdr_pane_get(self) -> None:
        store.record_pane_session("w3P:p11", "conv-moved", "/tmp/work")
        store.add_item(
            title="Moved pane item",
            pane_id="w3P:p11",
            conversation_id="conv-moved",
            use_environment=False,
        )
        store.record_pane_session("w99:p99", "conv-gone", "/tmp/gone")
        store.add_item(
            title="Destroyed pane item",
            pane_id="w99:p99",
            conversation_id="conv-gone",
            use_environment=False,
        )

        lock_path = self.state_file.with_suffix(self.state_file.suffix + ".lock")
        calls: list[tuple[str | None, str | None]] = []

        def fake_canonical(pane_id: str | None, *, herdr_session: str | None = None) -> str | None:
            calls.append((pane_id, herdr_session))
            with lock_path.open("a+", encoding="utf-8") as probe_file:
                fcntl.flock(probe_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(probe_file.fileno(), fcntl.LOCK_UN)
            return "w5F:p4" if pane_id == "w3P:p11" else None

        live_agents: list[dict[str, object]] = [
            {"pane_id": "w5F:p4", "agent": "agy", "agent_session": {"value": "conv-other"}},
        ]
        with mock.patch.object(store, "canonical_herdr_pane", side_effect=fake_canonical):
            stats = store.reconcile_herdr_state(live_agents=live_agents)

        self.assertEqual(stats["pruned_sessions"], 2)
        self.assertEqual(stats["migrated_items"], 1)
        self.assertEqual(calls.count(("w3P:p11", None)), 1)
        self.assertEqual(calls.count(("w99:p99", None)), 1)
        self.assertEqual(len(calls), 2)
        by_title = {item.title: item.pane_id for item in store.list_items(all_panes=True)}
        self.assertEqual(by_title["Moved pane item"], "w5F:p4")
        self.assertEqual(by_title["Destroyed pane item"], "w99:p99")

    def test_statusline_short_circuits_cascading_herdr_timeouts(self) -> None:
        calls: list[tuple[list[str], object]] = []

        def fake_run(cmd: list[str], *_args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            calls.append((list(cmd), kwargs.get("timeout")))
            raise subprocess.TimeoutExpired(cmd=["herdr"], timeout=0.5)

        os.environ.pop("WAITING_ON_YOU_SKIP_HERDR", None)
        with (
            mock.patch.object(store, "_herdr_bin", return_value="/usr/local/bin/herdr"),
            mock.patch.object(subprocess, "run", side_effect=fake_run),
        ):
            os.environ["HERDR_PANE_ID"] = "w1:p9"
            self.assertEqual(
                statusline.render_statusline({"conversation_id": "conv-timeout", "cwd": "/tmp/x"}),
                "",
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1], 0.5)

            calls.clear()
            os.environ.pop("HERDR_PANE_ID", None)
            self.assertEqual(
                statusline.render_statusline({"conversation_id": "conv-timeout", "cwd": "/tmp/x"}),
                "",
            )
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1], 0.5)

            calls.clear()
            self.assertEqual(store.canonical_herdr_pane("w1:p9"), "w1:p9")
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][1], 2)
            self.assertIs(type(calls[0][1]), int)

    def test_options_render_one_per_line(self) -> None:
        store.add_item(
            title="Pick deploy target",
            options=("Staging", "Production", "Canary"),
            conversation_id="conv-opt-lines",
        )
        win = self._run_fake_tui([ord("q")])
        opt1_entries = [t for t in win.texts if "[1] Staging" in t]
        opt2_entries = [t for t in win.texts if "[2] Production" in t]
        opt3_entries = [t for t in win.texts if "[3] Canary" in t]
        self.assertEqual(opt1_entries, ["[1] Staging"])
        self.assertEqual(opt2_entries, ["[2] Production"])
        self.assertEqual(opt3_entries, ["[3] Canary"])

    def test_multi_select_store_mcp_cli_and_route_rejection(self) -> None:
        tools = mcp_server.tools_for(codex=False)
        add_props = tools[0]["inputSchema"]["properties"]
        self.assertIn("multiSelect", add_props)

        bad_route = mcp_server.handle_tool_call(
            "add",
            {
                "title": "Pick regions",
                "options": ["fsn1", "hel1"],
                "multiSelect": True,
                "route": {"agent": "ops", "ref": "pick regions"},
            },
        )
        self.assertTrue(bad_route.get("isError"))
        self.assertIn("multiSelect", str(bad_route["content"][0]["text"]))

        ok = mcp_server.handle_tool_call(
            "add",
            {
                "title": "Pick regions",
                "options": ["fsn1", "hel1", "nbg1"],
                "multiSelect": True,
            },
        )
        self.assertFalse(ok.get("isError"))
        items = store.list_items(all_panes=True)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertTrue(item.multi_select)
        self.assertEqual(item.options, ("fsn1", "hel1", "nbg1"))

        # Empty answer on multi-select raises ValueError unless note_alone is used.
        with self.assertRaises(ValueError):
            store.format_answer_message(item)

        # Single choice keeps identical format; multiple choices are comma-separated quoted items.
        self.assertEqual(
            store.format_answer_message(item, choices=("hel1",)),
            f'The user picked "hel1" on the "Waiting on you" pane: Pick regions [{item.id}]',
        )
        self.assertEqual(
            store.format_answer_message(item, choices=("fsn1", "nbg1"), note="EU only"),
            f'The user picked "fsn1", "nbg1" on the "Waiting on you" pane: Pick regions [{item.id}]\nNote: EU only',
        )

        # CLI list marks multi-select and CLI answer accepts repeatable --choice.
        listed = subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "popup.py"), "list", "--all"],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            timeout=10,
            check=True,
        )
        self.assertIn("options (multi): fsn1, hel1, nbg1", listed.stdout)

        answered = subprocess.run(
            [
                sys.executable,
                str(SCRIPTS_DIR / "popup.py"),
                "answer",
                item.id,
                "--choice",
                "fsn1",
                "--choice",
                "nbg1",
                "--note",
                "after tests",
            ],
            capture_output=True,
            text=True,
            env=dict(os.environ),
            timeout=10,
            check=True,
        )
        self.assertIn(f"Answered [{item.id}]", answered.stdout)
        [pending] = store.drain_pending_answers(pane_id=item.pane_id, conversation_id=item.conversation_id)
        self.assertEqual(
            pending.text,
            f'The user picked "fsn1", "nbg1" on the "Waiting on you" pane: Pick regions [{item.id}]\nNote: after tests',
        )

    def test_tui_multi_select_toggle_draft_persistence_and_submit(self) -> None:
        item = store.add_item(
            title="Enable checks",
            options=("lint", "typecheck", "e2e"),
            multi_select=True,
            conversation_id="conv-multi-tui",
        )
        # Enter with nothing selected refuses to submit; toggling 3 then 1 and quitting persists draft choices.
        win1 = self._run_fake_tui([ord("\n"), ord("3"), ord("1"), ord("q")])
        joined1 = "\n".join(win1.texts)
        self.assertIn("[1] [ ] lint", joined1)
        self.assertIn("[3] [x] e2e", joined1)
        self.assertIn("Toggle at least one option first", joined1)
        self.assertEqual(store.drain_pending_answers(conversation_id="conv-multi-tui"), [])
        self.assertEqual(store.load_draft_choices(), {item.id: (0, 2)})

        # Reopening restores [x] on options 1 and 3; pressing 3 unchecks it, pressing 2 checks it, Enter submits in order.
        win2 = self._run_fake_tui(
            [ord("3"), ord("2"), ord("n"), ord("\n")],
            wch_events=[*"fast first", "\n"],
        )
        joined2 = "\n".join(win2.texts)
        self.assertIn("[1] [x] lint", joined2)
        self.assertIn("[2] [x] typecheck", joined2)
        self.assertIn("[3] [ ] e2e", joined2)
        self.assertIn("[Enter] Submit (2 selected)", joined2)

        [pending] = store.drain_pending_answers(conversation_id="conv-multi-tui")
        self.assertEqual(
            pending.text,
            f'The user picked "lint", "typecheck" on the "Waiting on you" pane: Enable checks [{item.id}]\nNote: fast first',
        )
        self.assertEqual(store.load_draft_choices(), {})

    def test_pty_vertical_options_and_multi_select_submit(self) -> None:
        item = store.add_item(
            title="Select checks",
            options=("Unit tests", "Lint pass", "Build"),
            multi_select=True,
            conversation_id="conv-pty-multi",
        )
        master_fd, slave_fd = pty.openpty()
        fcntl.ioctl(slave_fd, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 90, 0, 0))
        env = dict(os.environ)
        env["TERM"] = "xterm-256color"
        proc = subprocess.Popen(
            [sys.executable, str(SCRIPTS_DIR / "popup.py")],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            env=env,
            close_fds=True,
        )
        os.close(slave_fd)
        captured = bytearray()

        def drain(wait_s: float) -> None:
            deadline = time.monotonic() + wait_s
            while time.monotonic() < deadline:
                ready, _, _ = select.select([master_fd], [], [], 0.05)
                if not ready:
                    continue
                try:
                    chunk = os.read(master_fd, 65536)
                except OSError:
                    break
                if not chunk:
                    break
                captured.extend(chunk)

        try:
            drain(0.5)
            os.write(master_fd, b"1")
            drain(0.2)
            os.write(master_fd, b"3")
            drain(0.2)
            os.write(master_fd, b"\r")
            drain(0.4)
            rc = proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            os.close(master_fd)

        self.assertEqual(rc, 0)
        rendered = captured.decode("utf-8", errors="replace")
        # Both macOS (\n + CHA) and Linux ncurses (CUP) move to a new row between options.
        self.assertRegex(
            rendered,
            r"\[1\] \[ \] Unit tests(?:\r?\n\x1b\[\d+G|\x1b\[\d+;\d+H)\[2\] \[ \] Lint pass",
        )
        self.assertRegex(
            rendered,
            r"\[2\] \[ \] Lint pass(?:\r?\n\x1b\[\d+G|\x1b\[\d+;\d+H)\[3\] \[ \] Build",
        )
        self.assertIn("[1] [x] Unit tests", rendered)
        self.assertIn("[3] [x] Build", rendered)
        self.assertIn("[Enter] Submit (1 selected)", rendered)
        [pending] = store.drain_pending_answers(conversation_id="conv-pty-multi")
        self.assertEqual(
            pending.text,
            f'The user picked "Unit tests", "Build" on the "Waiting on you" pane: Select checks [{item.id}]',
        )

    def test_list_all_shows_peer_sessions_with_owner_metadata_and_scopes_resolve(self) -> None:
        item_self = store.add_item(
            title="Approve release deploy",
            pane_id="w1:p1",
            conversation_id="conv-coord",
            use_environment=False,
        )
        item_peer = store.add_item(
            title="Merge PR #42",
            pane_id="w1:p2",
            conversation_id="conv-mgr",
            options=("Merge", "Hold"),
            route=store.Route(agent="gates-mgr", ref="merge #42"),
            use_environment=False,
        )
        item_named = store.add_item(
            title="Rotate staging key",
            pane_id="w2:p3",
            herdr_session="ops",
            conversation_id="conv-ops",
            use_environment=False,
        )
        # Sibling Claude Code read-only peer snapshot.
        claude_open = store.claude_open_file_path()
        claude_open.write_text(
            json.dumps({
                "version": 1,
                "sessions": {
                    "cc-sess-1": {
                        "savedAt": time.time(),
                        "paneId": "w3:p4",
                        "items": [{"id": "cc0001", "title": "Confirm DNS cutover"}],
                    },
                },
            }),
            encoding="utf-8",
        )

        agents_by_session: dict[str | None, list[dict[str, object]]] = {
            "default": [
                {"pane_id": "w1:p1", "name": "coordinator", "agent": "agy", "agent_session": {"value": "conv-coord"}},
                {"pane_id": "w1:p2", "name": "backend-mgr", "agent": "agy", "agent_session": {"value": "conv-mgr"}},
                {"pane_id": "w3:p4", "name": "claude-worker", "agent": "claude", "agent_session": {"value": "cc-sess-1"}},
            ],
            "ops": [
                {"pane_id": "w2:p3", "name": "ops-mgr", "agent": "codex", "agent_session": {"value": "conv-ops"}},
            ],
        }

        with (
            mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-coord", "HERDR_PANE_ID": "w1:p1"}),
            mock.patch.object(store, "_herdr_bin", return_value="/usr/local/bin/herdr"),
            mock.patch.object(store, "_herdr_all_live_agents", return_value=agents_by_session),
        ):
            # Default (all omitted) and explicit all=False return only caller's own items.
            own_default = mcp_server.handle_tool_call("list", {})["content"][0]["text"]
            own_false = mcp_server.handle_tool_call("list", {"all": False})["content"][0]["text"]
            self.assertEqual(own_default, f"- [{item_self.id}] Approve release deploy")
            self.assertEqual(own_false, own_default)

            # all=True returns every open item across sessions with owner metadata.
            all_text = mcp_server.handle_tool_call("list", {"all": True})["content"][0]["text"]
            self.assertIn(f"- [{item_self.id}] Approve release deploy", all_text)
            self.assertIn("this session, agent: coordinator (agy), pane: w1:p1, session: conv-coord", all_text)
            self.assertIn(f"- [{item_peer.id}] Merge PR #42", all_text)
            self.assertIn("agent: backend-mgr (agy), pane: w1:p2, session: conv-mgr, route: gates-mgr", all_text)
            self.assertIn(f"- [{item_named.id}] Rotate staging key", all_text)
            self.assertIn("agent: ops-mgr (codex), pane: ops/w2:p3, session: conv-ops", all_text)
            self.assertIn("- [cc0001] Confirm DNS cutover", all_text)
            self.assertIn("agent: claude-worker (claude), pane: w3:p4, session: cc-sess-1", all_text)

            # Resolve stays scoped to caller's own items and refuses peer / external items clearly.
            deny_peer = mcp_server.handle_tool_call("resolve", {"id": item_peer.id})
            self.assertTrue(deny_peer.get("isError"))
            self.assertIn("belongs to another session", deny_peer["content"][0]["text"])
            self.assertIn("backend-mgr", deny_peer["content"][0]["text"])
            self.assertEqual(len(store.list_items(conversation_id="conv-mgr")), 1)

            deny_cc = mcp_server.handle_tool_call("resolve", {"id": "cc0001"})
            self.assertTrue(deny_cc.get("isError"))
            self.assertIn("belongs to another session", deny_cc["content"][0]["text"])

            # Resolving own item works.
            ok_own = mcp_server.handle_tool_call("resolve", {"id": item_self.id})
            self.assertNotIn("isError", ok_own)
            self.assertEqual(ok_own["content"][0]["text"], f"Removed {item_self.id}.")

            # Resolving nonexistent item keeps the standard message.
            missing = mcp_server.handle_tool_call("resolve", {"id": "dead00"})
            self.assertTrue(missing.get("isError"))
            self.assertEqual(missing["content"][0]["text"], "no item dead00 on the pane")

    def test_add_duplicate_detection_across_sessions_and_allow_duplicate_override(self) -> None:
        pr_item = store.add_item(
            title="Merge scro PR #42",
            detail="https://github.com/dsfaccini/scro/pull/42",
            pane_id="w1:p2",
            conversation_id="conv-mgr",
            use_environment=False,
        )
        apr_item = store.add_item(
            title="Approve prod deploy",
            detail="Run `scro approval approve apr_9f82ab12`",
            pane_id="w1:p2",
            conversation_id="conv-mgr",
            use_environment=False,
        )
        run_item = store.add_item(
            title="Investigate CI failure",
            detail="https://github.com/dsfaccini/scro/actions/runs/9876543210",
            pane_id="w1:p2",
            conversation_id="conv-mgr",
            use_environment=False,
        )
        cmd_item = store.add_item(
            title="Upgrade ashburn host",
            detail="Run `ashburn-upgrade` or `david-cmd wait ashburn-upgrade`",
            pane_id="w1:p2",
            conversation_id="conv-mgr",
            use_environment=False,
        )
        title_item = store.add_item(
            title="Plug in the SD card",
            pane_id="w1:p2",
            conversation_id="conv-mgr",
            use_environment=False,
        )
        store.claude_open_file_path().write_text(
            json.dumps({
                "version": 1,
                "sessions": {
                    "cc-sess-2": {
                        "savedAt": time.time(),
                        "paneId": "w4:p1",
                        "items": [
                            {
                                "id": "cc0002",
                                "title": "Rotate Cloudflare token",
                                "detail": "Token request tok_778899",
                            }
                        ],
                    },
                },
            }),
            encoding="utf-8",
        )

        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "conv-cos", "HERDR_PANE_ID": "w1:p1"}):
            # 1. Matching URL (subpath /files normalized to canonical PR URL).
            dup_url = mcp_server.handle_tool_call(
                "add",
                {"title": "Please review", "detail": "See https://github.com/dsfaccini/scro/pull/42/files"},
            )
            self.assertTrue(dup_url.get("isError"))
            self.assertIn(pr_item.id, dup_url["content"][0]["text"])
            self.assertIn("matching URL", dup_url["content"][0]["text"])
            self.assertIn("allowDuplicate: true", dup_url["content"][0]["text"])

            # 2. Matching PR ref without URL.
            dup_pr = mcp_server.handle_tool_call("add", {"title": "Approve PR #42 before merge"})
            self.assertTrue(dup_pr.get("isError"))
            self.assertIn(pr_item.id, dup_pr["content"][0]["text"])
            self.assertIn("matching PR/issue #42", dup_pr["content"][0]["text"])

            # 3. Matching approval ID.
            dup_apr = mcp_server.handle_tool_call("add", {"title": "Pending approval", "detail": "ID: apr_9f82ab12"})
            self.assertTrue(dup_apr.get("isError"))
            self.assertIn(apr_item.id, dup_apr["content"][0]["text"])
            self.assertIn("matching ID apr_9f82ab12", dup_apr["content"][0]["text"])

            # 4. Matching run ID.
            dup_run = mcp_server.handle_tool_call("add", {"title": "Re-run failed job", "detail": "run 9876543210"})
            self.assertTrue(dup_run.get("isError"))
            self.assertIn(run_item.id, dup_run["content"][0]["text"])
            self.assertIn("matching run ID 9876543210", dup_run["content"][0]["text"])

            # 5. Matching command name.
            dup_cmd = mcp_server.handle_tool_call("add", {"title": "Please run ashburn-upgrade"})
            self.assertTrue(dup_cmd.get("isError"))
            self.assertIn(cmd_item.id, dup_cmd["content"][0]["text"])
            self.assertIn("matching command `ashburn-upgrade`", dup_cmd["content"][0]["text"])

            # 6. High title token overlap.
            dup_title = mcp_server.handle_tool_call("add", {"title": "Plug in SD card"})
            self.assertTrue(dup_title.get("isError"))
            self.assertIn(title_item.id, dup_title["content"][0]["text"])
            self.assertIn("similar title", dup_title["content"][0]["text"])

            # 7. Cross-harness duplicate against Claude Code open item.
            dup_cc = mcp_server.handle_tool_call("add", {"title": "Approve token", "detail": "Handle tok_778899"})
            self.assertTrue(dup_cc.get("isError"))
            self.assertIn("cc0002", dup_cc["content"][0]["text"])
            self.assertIn("agent: claude", dup_cc["content"][0]["text"])

            # Non-match cases MUST NOT be blocked.
            # Different PR in same repo (disjoint explicit IDs prevent title similarity false positive).
            ok_diff_pr = mcp_server.handle_tool_call(
                "add",
                {"title": "Merge scro PR #43", "detail": "https://github.com/dsfaccini/scro/pull/43"},
            )
            self.assertNotIn("isError", ok_diff_pr)

            # Same PR number in a different explicit repo.
            ok_diff_repo = mcp_server.handle_tool_call(
                "add",
                {"title": "Merge other PR #42", "detail": "https://github.com/other/repo/pull/42"},
            )
            self.assertNotIn("isError", ok_diff_repo)

            # Identical title with a different approval ID.
            ok_diff_apr = mcp_server.handle_tool_call(
                "add",
                {"title": "Approve prod deploy", "detail": "Run `scro approval approve apr_111111`"},
            )
            self.assertNotIn("isError", ok_diff_apr)

            # Distinct environments with low title overlap.
            ok_distinct = mcp_server.handle_tool_call("add", {"title": "Approve staging deploy"})
            self.assertNotIn("isError", ok_distinct)

            # Explicit allowDuplicate: true bypasses duplicate rejection.
            ok_override = mcp_server.handle_tool_call(
                "add",
                {"title": "Plug in SD card", "allowDuplicate": True},
            )
            self.assertNotIn("isError", ok_override)

            # Once peer resolves its item, adding the same ask without allowDuplicate succeeds.
            store.resolve_item(run_item.id)
            ok_after_resolve = mcp_server.handle_tool_call(
                "add",
                {"title": "Re-run failed job", "detail": "run 9876543210"},
            )
            self.assertNotIn("isError", ok_after_resolve)


if __name__ == "__main__":
    unittest.main()
