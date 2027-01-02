from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import codex_hook
import mcp_server
import store


class CodexWaitingOnYouTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        environment = patch.dict(os.environ, {
            "WAITING_ON_YOU_STATE_FILE": str(Path(directory.name) / "state.json"),
            "WAITING_ON_YOU_SKIP_HERDR": "1",
            "HERDR_PANE_ID": "other-pane",
        })
        environment.start()
        for var in ("HERDR_SESSION", "HERDR_SOCKET_PATH", "HERDR_ACTIVE_PANE_ID", "HERDR_MANAGER_SESSION"):
            os.environ.pop(var, None)
        self.addCleanup(environment.stop)

    def call_tool(self, thread: str, name: str, **arguments: object) -> dict[str, object]:
        hook = codex_hook.handle_hook({
            "hook_event_name": "PreToolUse",
            "session_id": thread,
            "cwd": "/same-checkout",
            "tool_input": arguments,
        })
        return mcp_server.handle_tool_call(name, hook["hookSpecificOutput"]["updatedInput"], codex=True)

    def test_thread_binding_ignores_inherited_pane_and_stale_tool_arguments(self) -> None:
        self.assertTrue(mcp_server.handle_tool_call("add", {"title": "Unbound"}, codex=True)["isError"])
        self.call_tool("first", "add", title="Confirm", options=["Yes", "No"], _woy_thread="second")
        item, = store.list_items(all_panes=True)
        self.assertEqual(item.conversation_id, "first")
        self.assertEqual(item.cwd, "/same-checkout")
        self.assertIsNone(item.pane_id)
        self.assertIn(item.id, self.call_tool("first", "list")["content"][0]["text"])
        self.assertNotIn(item.id, self.call_tool("second", "list")["content"][0]["text"])
        self.assertTrue(self.call_tool("second", "resolve", id=item.id)["isError"])

        _, _, mode = store.answer_item(item.id, choice="Yes")
        self.assertEqual(mode, "queued")
        self.assertEqual(codex_hook.handle_hook({"hook_event_name": "Stop", "session_id": "second"}), {})
        stop = {"hook_event_name": "Stop", "session_id": "first"}
        output = codex_hook.handle_hook(stop)
        self.assertEqual(output["decision"], "block")
        self.assertIn('picked "Yes"', output["reason"])
        self.assertEqual(codex_hook.handle_hook(stop), {})

    def test_markdown_add_argument_stores_the_flag(self) -> None:
        self.call_tool("first", "add", title="Doc", detail="# Hi", markdown=True)
        self.call_tool("first", "add", title="Plain", detail="run make")
        by_title = {item.title: item.markdown for item in store.list_items(all_panes=True)}
        self.assertEqual(by_title, {"Doc": True, "Plain": False})

    def test_replies_and_notices_reach_the_next_prompt(self) -> None:
        with patch.object(store, "live_pane_conversation", return_value="first"):
            self.call_tool("first", "add", title="Choose a label", textAnswer=True)
            self.call_tool("first", "add", title="Optional action")
        reply, dismiss = store.list_items(all_panes=True)
        self.assertEqual(reply.pane_id, "other-pane")
        store.answer_item(reply.id, note="A label")
        store.dismiss_item(dismiss.id)

        stop = {"hook_event_name": "Stop", "session_id": "first", "stop_hook_active": True}
        self.assertEqual(codex_hook.handle_hook(stop), {})
        prompt = {"hook_event_name": "UserPromptSubmit", "session_id": "first"}
        result = codex_hook.handle_hook(prompt)
        context = result["hookSpecificOutput"]["additionalContext"]
        self.assertIn("A label", context)
        self.assertIn("Optional action", context)
        self.assertEqual(codex_hook.handle_hook(prompt), {})

    def test_moved_pane_resolves_live_pane_when_env_pane_is_dead(self) -> None:
        live_agents = [{"pane_id": "w8:p4", "agent": "codex", "agent_session": {"value": "first"}}]
        with (
            patch.object(store, "_herdr_live_agents", return_value=live_agents),
            patch.object(store, "live_pane_conversation", return_value="first"),
        ):
            self.call_tool("first", "add", title="After move")
        (item,) = store.list_items(all_panes=True)
        self.assertEqual(item.pane_id, "w8:p4")

    def test_list_all_duplicate_detection_and_scoped_resolve_across_threads(self) -> None:
        self.call_tool(
            "first",
            "add",
            title="Merge scro PR #42",
            detail="https://github.com/dsfaccini/scro/pull/42",
        )
        (first_item,) = store.list_items(all_panes=True)

        # Default list stays scoped to calling thread; all=True exposes peer thread with owner metadata.
        self.assertEqual(self.call_tool("second", "list")["content"][0]["text"], "Nothing waiting on you.")
        all_text = self.call_tool("second", "list", all=True)["content"][0]["text"]
        self.assertIn(first_item.id, all_text)
        self.assertIn("session: first", all_text)

        # Duplicate add from second thread is rejected unless allowDuplicate is true.
        dup = self.call_tool("second", "add", title="Review PR #42")
        self.assertTrue(dup.get("isError"))
        self.assertIn(first_item.id, dup["content"][0]["text"])
        self.assertIn("session: first", dup["content"][0]["text"])

        ok_distinct = self.call_tool("second", "add", title="Review PR #43")
        self.assertNotIn("isError", ok_distinct)

        ok_override = self.call_tool("second", "add", title="Review PR #42", allowDuplicate=True)
        self.assertNotIn("isError", ok_override)

        # Cross-thread resolve is refused with ownership explanation.
        deny_resolve = self.call_tool("second", "resolve", id=first_item.id)
        self.assertTrue(deny_resolve.get("isError"))
        self.assertIn("belongs to another session", deny_resolve["content"][0]["text"])
        self.assertEqual(len(store.list_items(conversation_id="first")), 1)
