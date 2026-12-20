import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import statusline


def _iso(epoch: float) -> str:
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class StatuslineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_env = os.environ.get("ANTIGRAVITY_APP_DATA_DIR")
        os.environ["ANTIGRAVITY_APP_DATA_DIR"] = self.tmp.name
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
        if self.old_env is None:
            os.environ.pop("ANTIGRAVITY_APP_DATA_DIR", None)
        else:
            os.environ["ANTIGRAVITY_APP_DATA_DIR"] = self.old_env
        self.tmp.cleanup()

    def _write_last(self, epoch: float):
        record = {
            "type": "PLANNER_RESPONSE",
            "created_at": _iso(epoch),
            "content": "done",
        }
        self.transcript.write_text(json.dumps(record) + "\n", encoding="utf-8")

    def test_stale_last_message_prints_line(self):
        self._write_last(self.now - 3 * 86400)
        line = statusline.handle(
            {"conversation_id": self.conversation_id}, now=self.now
        )
        self.assertIn("Last message: ", line)
        self.assertIn("3d ago", line)

    def test_fresh_last_message_prints_nothing(self):
        self._write_last(self.now)
        self.assertEqual(
            statusline.handle(
                {"conversation_id": self.conversation_id}, now=self.now
            ),
            "",
        )

    def test_missing_transcript_prints_nothing(self):
        self.assertEqual(
            statusline.handle(
                {"conversation_id": self.conversation_id}, now=self.now
            ),
            "",
        )

    def test_missing_conversation_id_prints_nothing(self):
        self.assertEqual(statusline.handle({}, now=self.now), "")


if __name__ == "__main__":
    unittest.main()
