import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import activity
import statusline


class AppServerFixture:
    def __init__(self):
        self.closed = False
        self.calls = []
        self.children = {"root": [
            {"id": "child", "agentNickname": "Explorer", "model": "configured", "preview": "Read the files"},
            {"id": "older", "agentRole": "researcher", "model": "recorded"},
        ]}
        self.archived = {"root": [{"id": "closed", "agentNickname": "Closed worker"}]}
        self.history = {"root": [{"startedAt": 50, "completedAt": 100, "status": "completed"}]}

    def request(self, method, params):
        self.calls.append((method, params))
        if method == "thread/list":
            children = self.archived if params.get("archived") else self.children
            return {"data": children.get(params["ancestorThreadId"], []).copy()}
        if method == "thread/turns/list":
            return {"data": self.history.get(params["threadId"], [])}
        raise AssertionError(method)

    def close(self):
        self.closed = True


class SessionDetailsTest(unittest.TestCase):
    def setUp(self):
        home = tempfile.TemporaryDirectory()
        self.addCleanup(home.cleanup)
        environment = patch.dict(os.environ, {"CODEX_HOME": home.name})
        environment.start()
        self.addCleanup(environment.stop)
        self.server = AppServerFixture()
        self.footer = statusline.Statusline(self.server)

    def render(self, thread, now):
        state = {"thread": {"id": thread, "model": {"display_name": "Codex"}}}
        tree = self.footer.render(state, now=now)
        return [node["children"][0] for node in tree["children"]]

    def test_resumed_thread_uses_saved_time_until_a_new_message(self):
        self.assertEqual(self.render("root", 999)[0], "Codex")
        self.assertFalse(any("Last message" in row for row in self.render("root", 999)))
        self.assertIn("15m ago", self.render("root", 1000)[1])
        activity.record({"hook_event_name": "UserPromptSubmit", "session_id": "root"}, 1001)
        self.assertFalse(any("Last message" in row for row in self.render("root", 1002)))
        activity.record({
            "hook_event_name": "Stop", "session_id": "root", "last_assistant_message": "ok",
        }, 1020)
        self.assertNotIn("Explorer", " ".join(self.render("other", 1920)))
        self.assertIn("15m ago", self.render("root", 1920)[1])

    def test_subagents_use_latest_model_input_and_accumulated_output(self):
        for model, inputs, outputs in [("first", 100, 12), ("actual", 200, 14)]:
            activity.record({
                "hook_event_name": "PostModelRequest", "kind": "sampling",
                "session_id": "root", "thread_id": "child", "agent_id": "child", "model": model,
                "token_usage": {"input_tokens": inputs, "output_tokens": outputs},
            }, 500)
        self.assertIn("Explorer · actual · 226 tokens · Read the files", self.render("root", 500))
        self.assertIn("researcher · recorded", self.render("root", 500))
        self.assertIn("Closed worker", self.render("root", 500))
        self.assertEqual(self.render("elsewhere", 500), ["Codex"])

    def test_stdin_hook_and_mcp_resource(self):
        subprocess.run(
            [sys.executable, str(ROOT / "activity.py")],
            input=json.dumps({"hook_event_name": "UserPromptSubmit", "session_id": "root"}),
            text=True, capture_output=True, check=True,
        )
        tools = statusline.respond("tools/list", {}, self.footer)
        uri = tools["tools"][0]["_meta"]["openai/ui"]["entrypoints"][0]["resourceUri"]
        with patch.object(statusline.time, "time", return_value=1000):
            response = statusline.respond("resources/read", {
                "uri": uri, "_meta": {statusline.SNAPSHOT: {"thread": {"id": "root"}}},
            }, self.footer)
        contents = response["contents"]
        self.assertEqual(len(contents), 1)
        self.assertEqual(contents[0]["mimeType"], "application/json")
        self.assertIn("Explorer", contents[0]["text"])
        self.assertNotIn("Last message", contents[0]["text"])


if __name__ == "__main__":
    unittest.main()
