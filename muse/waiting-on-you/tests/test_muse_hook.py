import os
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
os.environ["HERDR_PANE_ID"] = "w99:p1"
os.environ["WAITING_ON_YOU_SKIP_HERDR"] = "1"
for _var in ("HERDR_SESSION", "HERDR_SOCKET_PATH", "HERDR_ACTIVE_PANE_ID", "HERDR_MANAGER_SESSION"):
    os.environ.pop(_var, None)
_TMP = tempfile.TemporaryDirectory()
os.environ["WAITING_ON_YOU_STATE_FILE"] = str(Path(_TMP.name) / "state.json")

import muse_hook
import store


def _session_start():
    return muse_hook.handle_hook(
        {"hook_event_name": "SessionStart", "session_id": "sess-1", "cwd": "/tmp"}
    )


class MuseHookTest(unittest.TestCase):
    def test_session_start_records_and_hints(self):
        out = _session_start()
        self.assertIn("woy add tool", out["hookSpecificOutput"]["additionalContext"])
        import json

        state = json.loads(Path(os.environ["WAITING_ON_YOU_STATE_FILE"]).read_text())
        self.assertEqual(state["paneSessions"]["w99:p1"]["conversationId"], "sess-1")

    def test_user_prompt_drains_answers_once(self):
        _session_start()
        item = store.add_item(
            "Deploy?", options=("Yes", "No"), pane_id="w99:p1",
            conversation_id="sess-1", cwd="/tmp", use_environment=False,
        )
        store.answer_item(item.id, choice="Yes")
        out = muse_hook.handle_hook(
            {"hook_event_name": "UserPromptSubmit", "session_id": "sess-1", "cwd": "/tmp"}
        )
        self.assertIn("Yes", out["hookSpecificOutput"]["additionalContext"])
        again = muse_hook.handle_hook(
            {"hook_event_name": "UserPromptSubmit", "session_id": "sess-1", "cwd": "/tmp"}
        )
        self.assertEqual(again, {})

    def test_stop_blocks_with_answers_once(self):
        _session_start()
        item = store.add_item(
            "Ship it?", options=("Ship",), pane_id="w99:p1",
            conversation_id="sess-1", cwd="/tmp", use_environment=False,
        )
        store.answer_item(item.id, choice="Ship")
        out = muse_hook.handle_hook(
            {"hook_event_name": "Stop", "session_id": "sess-1", "cwd": "/tmp", "stop_hook_active": False}
        )
        self.assertEqual(out.get("decision"), "block")
        self.assertIn("Ship", out.get("reason", ""))

    def test_copies_match_shared_core(self):
        root = Path(__file__).resolve().parents[3]
        for name in ("store.py", "mcp_server.py", "agy_tasks.py"):
            self.assertEqual(
                (SCRIPTS / name).read_bytes(),
                (root / "antigravity" / "waiting-on-you" / "scripts" / name).read_bytes(),
                name,
            )


class BindingTest(unittest.TestCase):
    def test_pane_from_agent_list_matches_session(self):
        agents = [
            {"pane_id": "w1:p1", "agent_session": {"value": "other"}},
            {"pane_id": "w1:p2", "agent_session": {"value": "sess-9"}},
        ]
        self.assertEqual(muse_hook.pane_from_agent_list(agents, "sess-9"), "w1:p2")
        self.assertIsNone(muse_hook.pane_from_agent_list(agents, "nope"))
        self.assertIsNone(muse_hook.pane_from_agent_list("junk", "sess-9"))

    def test_mcp_wrapper_binds_session_env(self):
        import mcp_woy

        _session_start()
        environ = {"MUSE_SESSION_ID": "sess-1"}
        mcp_woy.apply_binding_env(environ)
        self.assertEqual(environ["ANTIGRAVITY_CONVERSATION_ID"], "sess-1")
        self.assertEqual(environ["HERDR_PANE_ID"], "w99:p1")

    def test_moved_pane_resolves_live_pane_when_env_pane_is_dead(self):
        from unittest import mock

        import mcp_woy

        live_agents = [{"pane_id": "w5:p2", "agent": "muse", "agent_session": {"value": "sess-moved"}}]
        with mock.patch.object(store, "_herdr_live_agents", return_value=live_agents):
            self.assertEqual(muse_hook.pane_for_session("sess-moved"), "w5:p2")
            environ = {"MUSE_SESSION_ID": "sess-moved"}
            mcp_woy.apply_binding_env(environ)
            self.assertEqual(environ["HERDR_PANE_ID"], "w5:p2")

    def test_mcp_wrapper_binds_session_env_across_named_herdr_session(self):
        import mcp_woy

        store.record_pane_session("w99:p2", "sess-named", "/tmp", herdr_session="ops")
        environ = {"MUSE_SESSION_ID": "sess-named"}
        mcp_woy.apply_binding_env(environ)
        self.assertEqual(environ["ANTIGRAVITY_CONVERSATION_ID"], "sess-named")
        self.assertEqual(environ["HERDR_PANE_ID"], "w99:p2")
        self.assertEqual(environ["HERDR_SESSION"], "ops")

    def test_mcp_list_all_duplicate_detection_and_scoped_resolve(self):
        from unittest import mock

        import mcp_server
        import mcp_woy

        store.record_pane_session("w88:p1", "muse-a", "/tmp")
        store.record_pane_session("w88:p2", "muse-b", "/tmp")

        env_a = mcp_woy.apply_binding_env({"MUSE_SESSION_ID": "muse-a"})
        with mock.patch.dict(os.environ, env_a, clear=False):
            added = mcp_server.handle_tool_call(
                "add",
                {"title": "Approve release PR #77", "detail": "https://github.com/dsfaccini/scro/pull/77"},
            )
            self.assertNotIn("isError", added)
            item_id = added["content"][0]["text"].split("Added as ")[1].split(".")[0]

        env_b = mcp_woy.apply_binding_env({"MUSE_SESSION_ID": "muse-b"})
        with mock.patch.dict(os.environ, env_b, clear=False):
            self.assertEqual(mcp_server.handle_tool_call("list", {})["content"][0]["text"], "Nothing waiting on you.")
            all_text = mcp_server.handle_tool_call("list", {"all": True})["content"][0]["text"]
            self.assertIn(item_id, all_text)
            self.assertIn("pane: w88:p1", all_text)
            self.assertIn("session: muse-a", all_text)

            dup = mcp_server.handle_tool_call("add", {"title": "Merge PR #77"})
            self.assertTrue(dup.get("isError"))
            self.assertIn(item_id, dup["content"][0]["text"])

            ok = mcp_server.handle_tool_call("add", {"title": "Merge PR #77", "allowDuplicate": True})
            self.assertNotIn("isError", ok)
            own_id = ok["content"][0]["text"].split("Added as ")[1].split(".")[0]

            deny = mcp_server.handle_tool_call("resolve", {"id": item_id})
            self.assertTrue(deny.get("isError"))
            self.assertIn("belongs to another session", deny["content"][0]["text"])

            self.assertNotIn("isError", mcp_server.handle_tool_call("resolve", {"id": own_id}))

        store.resolve_item(item_id)


if __name__ == "__main__":
    unittest.main()
