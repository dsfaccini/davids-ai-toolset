import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import last_message


class LastMessageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_env = os.environ.get("XDG_DATA_HOME")
        os.environ["XDG_DATA_HOME"] = self.tmp.name
        self.session_id = "sess-old"
        folder = Path(self.tmp.name) / "muse/sessions/2026/01/01" / self.session_id
        folder.mkdir(parents=True)
        self.transcript = folder / "session.jsonl"

    def tearDown(self):
        if self.old_env is None:
            os.environ.pop("XDG_DATA_HOME", None)
        else:
            os.environ["XDG_DATA_HOME"] = self.old_env

    def _write_last(self, epoch_seconds):
        record = {"recorded_at": int(epoch_seconds * 1_000_000)}
        self.transcript.write_text(json.dumps(record) + "\n")

    def _payload(self):
        return {"hook_event_name": "SessionStart", "session_id": self.session_id}

    def test_stale_session_reports_age(self):
        self._write_last(time.time() - 3 * 86400)
        out = last_message.handle_hook(self._payload())
        context = out["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(context.startswith("Last message: "), context)
        self.assertIn("3d ago", context)

    def test_fresh_session_is_silent(self):
        self._write_last(time.time())
        self.assertEqual(last_message.handle_hook(self._payload()), {})

    def test_missing_session_is_silent(self):
        self.transcript.unlink(missing_ok=True)
        self.assertEqual(last_message.handle_hook(self._payload()), {})


if __name__ == "__main__":
    unittest.main()
