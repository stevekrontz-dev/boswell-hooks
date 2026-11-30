from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def _transcript(path: Path, session_id: str, prompt: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "type": "user", "sessionId": session_id,
        "message": {"role": "user", "content": prompt}}) + "\n", encoding="utf-8")
    return path


class TranscriptCaptureTargetsTheEndingSession(unittest.TestCase):
    """SessionEnd must capture the transcript it is about, not the newest one."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        env = {"CLAUDE_PROJECTS_DIR": str(base / "projects"),
               "BOSWELL_HOOK_STATE": str(base / "state"),
               "BOSWELL_TRANSCRIPTS_ARCHIVE": str(base / "archive")}
        self.env = mock.patch.dict(os.environ, env)
        self.env.start()
        for name in ("config", "transcript_monitor"):
            sys.modules.pop(name, None)
        self.tm = importlib.import_module("transcript_monitor")
        projects = base / "projects" / "proj"
        self.ending = _transcript(projects / "ending.jsonl", "ending-session", "mine")
        time.sleep(0.02)
        # A concurrent session written AFTER the ending one — the newest file.
        self.other = _transcript(projects / "other.jsonl", "other-session", "not mine")
        os.utime(self.other, (time.time() + 5, time.time() + 5))

    def tearDown(self):
        self.env.stop()
        for name in ("config", "transcript_monitor"):
            sys.modules.pop(name, None)
        self.tmp.cleanup()

    def _queued_ids(self):
        return [e["session_id"] for e in self.tm._read_queue()]

    def test_named_transcript_wins_over_newest_file(self):
        self.tm.capture(str(self.ending))
        self.assertEqual(self._queued_ids(), [self.tm.parse_session(self.ending)["session_id"]])
        self.assertNotIn(self.tm.parse_session(self.other)["session_id"], self._queued_ids())

    def test_named_but_missing_transcript_captures_nothing(self):
        # --no-session-persistence: the event names a transcript that never exists.
        self.tm.capture(str(Path(self.tmp.name) / "projects" / "proj" / "absent.jsonl"))
        self.assertEqual(self._queued_ids(), [])

    def test_no_path_keeps_legacy_newest_file_fallback(self):
        self.tm.capture()
        self.assertEqual(self._queued_ids(), [self.tm.parse_session(self.other)["session_id"]])


if __name__ == "__main__":
    unittest.main()
