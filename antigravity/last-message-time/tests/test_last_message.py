import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import last_message


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _text(epoch: float) -> dict:
    return {"type": "PLANNER_RESPONSE", "created_at": _iso(epoch), "content": "done"}


def _prompt(epoch: float) -> dict:
    return {
        "type": "USER_INPUT",
        "source": "USER_EXPLICIT",
        "created_at": _iso(epoch),
        "content": "hello",
    }


class LastMessageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_env = {
            key: os.environ.get(key)
            for key in ("ANTIGRAVITY_APP_DATA_DIR", "PLUGIN_DATA")
        }
        os.environ["ANTIGRAVITY_APP_DATA_DIR"] = self.tmp.name
        os.environ["PLUGIN_DATA"] = str(Path(self.tmp.name) / "plugin-data")
        self.conversation_id = "conv-old"
        folder = (
            Path(self.tmp.name)
            / "brain"
            / self.conversation_id
            / ".system_generated"
            / "logs"
        )
        folder.mkdir(parents=True)
        self.transcript = folder / "transcript_full.jsonl"
        self.now = 1_700_000_000.0

    def tearDown(self):
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.tmp.cleanup()

    def _write(self, records):
        lines = [r if isinstance(r, str) else json.dumps(r) for r in records]
        self.transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def _payload(self, event="PreInvocation", **extra):
        payload = {
            "hookEventName": event,
            "conversationId": self.conversation_id,
            "transcriptPath": str(self.transcript),
        }
        payload.update(extra)
        return payload

    def _label(self, out):
        step = out["injectSteps"][0]["systemMessage"]
        self.assertEqual(step["systemMessage"], step["metadata"]["user_markdown"])
        return step["metadata"]["user_markdown"]

    def test_stale_last_message_reports_before_current_prompt(self):
        self._write([_text(self.now - 3 * 86400), _prompt(self.now)])
        out = last_message.handle_hook(
            self._payload(invocationNum=0), now=self.now
        )
        label = self._label(out)
        self.assertTrue(label.startswith("Last message: "), label)
        self.assertIn("3d ago", label)

    def test_same_last_message_reports_once(self):
        self._write([_text(self.now - 3 * 86400), _prompt(self.now)])
        payload = self._payload(invocationNum=0)
        last_message.handle_hook(payload, now=self.now)
        self.assertEqual(last_message.handle_hook(payload, now=self.now), {})

    def test_fresh_last_message_is_silent(self):
        self._write([_text(self.now), _prompt(self.now)])
        self.assertEqual(
            last_message.handle_hook(
                self._payload(invocationNum=0), now=self.now
            ),
            {},
        )

    def test_current_prompt_alone_is_silent(self):
        self._write([_prompt(self.now)])
        self.assertEqual(
            last_message.handle_hook(
                self._payload(invocationNum=0), now=self.now
            ),
            {},
        )

    def test_later_invocations_are_silent(self):
        self._write([_text(self.now - 3 * 86400), _prompt(self.now)])
        self.assertEqual(
            last_message.handle_hook(
                self._payload(invocationNum=1), now=self.now
            ),
            {},
        )

    def test_session_start_reports_last_message(self):
        self._write([_text(self.now - 3 * 86400)])
        out = last_message.handle_hook(self._payload(event="SessionStart"), now=self.now)
        self.assertIn("3d ago", self._label(out))

    def test_missing_transcript_is_silent(self):
        self.transcript.unlink(missing_ok=True)
        self.assertEqual(
            last_message.handle_hook(
                self._payload(invocationNum=0), now=self.now
            ),
            {},
        )

    def test_malformed_lines_are_skipped(self):
        self._write(["not json", _text(self.now - 3 * 86400), _prompt(self.now)])
        out = last_message.handle_hook(
            self._payload(invocationNum=0), now=self.now
        )
        self.assertIn("3d ago", self._label(out))

    def test_unknown_event_is_silent(self):
        self._write([_text(self.now - 3 * 86400)])
        self.assertEqual(
            last_message.handle_hook(self._payload(event="Stop"), now=self.now),
            {},
        )


if __name__ == "__main__":
    unittest.main()
