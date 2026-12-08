#!/usr/bin/env python3
"""Unit and integration tests for Antigravity waiting-on-you plugin."""

from __future__ import annotations

import curses
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from pathlib import Path
from unittest import mock

PLUGIN_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = PLUGIN_DIR / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import hook  # noqa: E402
import mcp_server  # noqa: E402
import popup  # noqa: E402
import statusline  # noqa: E402
import store  # noqa: E402


class _FakeWindow:
    def __init__(
        self,
        events: list[int | Callable[[], int]],
        wch_events: list[str | int] | None = None,
    ) -> None:
        self._events = list(events)
        self._wch_events = list(wch_events or [])
        self.getch_calls = 0

    def timeout(self, _delay: int) -> None:
        pass

    def erase(self) -> None:
        pass

    def getmaxyx(self) -> tuple[int, int]:
        return (24, 80)

    def move(self, _y: int, _x: int) -> None:
        pass

    def clrtoeol(self) -> None:
        pass

    def attron(self, _attr: int) -> None:
        pass

    def attroff(self, _attr: int) -> None:
        pass

    def addnstr(self, _y: int, _x: int, _text: str, _n: int, _attr: int = 0) -> None:
        pass

    def refresh(self) -> None:
        pass

    def getch(self) -> int:
        self.getch_calls += 1
        if not self._events:
            raise AssertionError("TUI requested input after it should have exited")
        event = self._events.pop(0)
        return event() if callable(event) else event

    def get_wch(self) -> str | int:
        if not self._wch_events:
            raise AssertionError("TUI prompt requested key after wch_events exhausted")
        return self._wch_events.pop(0)


class WaitingOnYouTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.state_file = self.tmp / "state.json"
        self.old_env = dict(os.environ)
        os.environ["WAITING_ON_YOU_STATE_FILE"] = str(self.state_file)
        os.environ["WAITING_ON_YOU_SKIP_HERDR"] = "1"
        os.environ["HERDR_PANE_ID"] = "w1:p1"
        os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)

    def tearDown(self) -> None:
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

    def test_herdr_sync_and_idle_prompt_delivery(self) -> None:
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
        _, _, mode = store.answer_item(item.id)
        self.assertEqual(mode, "prompt")
        self.assertEqual(store.drain_pending_answers(conversation_id="conv-7"), [])

        logged = log_file.read_text(encoding="utf-8").splitlines()
        self.assertIn("pane report-metadata w1:p1 --source waiting-on-you --token waiting_on_you=1", logged)
        self.assertIn("pane report-metadata w1:p1 --source waiting-on-you --clear-token waiting_on_you", logged)
        self.assertTrue(any(line.startswith("agent prompt w1:p1 The user marked done") for line in logged))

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
        self.assertIn(item.id, listed.stdout)
        self.assertIn("Pick deploy target", listed.stdout)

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
        wch_events: list[str | int] | None = None,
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

        win = self._run_fake_tui([ord("d"), resolve_second])
        self.assertEqual(win.getch_calls, 2)
        self.assertEqual(store.list_items(all_panes=True), [])
        self.assertIsNone(store.resolve_item(item1.id))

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
        win2 = self._run_fake_tui([ord("n")], wch_events=["o", "k", "\x16", "\n"])
        self.assertEqual(win2.getch_calls, 1)
        pending2 = store.drain_pending_answers(conversation_id="conv-img")
        self.assertEqual(len(pending2), 1)
        self.assertEqual(pending2[0].images, (str(img2),))
        self.assertIn("ok", pending2[0].text)
        self.assertIn(f"Image: {img2}", pending2[0].text)
        self.assertIn(item2.id, pending2[0].text)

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
        item = store.add_item(title="Check UI", conversation_id="conv-pax", delivery="queue")
        _, _, mode = store.answer_item(item.id, note="see attached", images=(str(img),))
        self.assertEqual(mode, "queued")

        pending = store.drain_pending_answers(conversation_id="conv-pax")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0].images, (str(img),))
        logged = log_file.read_text(encoding="utf-8").splitlines()
        self.assertFalse(any(line.startswith("agent prompt") for line in logged))


if __name__ == "__main__":
    unittest.main()
