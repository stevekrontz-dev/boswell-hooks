from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import prompt_retrieval  # noqa: E402


ROWS = [{"message": "m", "commit": "abc", "content_type": "memory",
         "match": 0.6, "recorded": "2026-09-23 00:00:00", "age": "1h ago",
         "content": "{\"k\": \"v\"}"}]


class MemoryWrapperTests(unittest.TestCase):
    def test_memory_context_is_the_userpromptsubmit_payload(self):
        out = prompt_retrieval.memory_context(ROWS)
        ctx = out["hookSpecificOutput"]
        self.assertEqual(ctx["hookEventName"], "UserPromptSubmit")
        self.assertTrue(ctx["additionalContext"].startswith(
            prompt_retrieval.MEMORY_PREAMBLE))
        self.assertIn("CHECK THE `age` FIELD", ctx["additionalContext"])
        self.assertEqual(
            json.loads(ctx["additionalContext"][len(prompt_retrieval.MEMORY_PREAMBLE):]),
            ROWS)

    def test_canary_injector_emits_the_production_wrapper(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "rows.json"
            fixture.write_text(json.dumps(ROWS), encoding="utf-8")
            proc = subprocess.run(
                [sys.executable, str(ROOT / "evals" / "canary_inject.py"),
                 str(fixture)],
                input="{}", capture_output=True, text=True, encoding="utf-8",
                check=True)
        self.assertEqual(json.loads(proc.stdout),
                         prompt_retrieval.memory_context(ROWS))


NOTIFICATION = (
    "<task-notification>\n<task-id>by44r8flk</task-id>\n"
    "<tool-use-id>toolu_01T1PKY21r45eF82sqWoa36F</tool-use-id>\n"
    "<output-file>C:\\Users\\x\\tasks\\by44r8flk.output</output-file>\n"
    "<status>completed</status>\n"
    "<summary>Background command \"Score local embedders, then remove export "
    "and image\" completed (exit code 0)</summary>\n</task-notification>")


class TaskNotificationTests(unittest.TestCase):
    """Background-task completions are not human prompts (measured 2026-12-02:
    96% of notification turns got an injection, mostly the same unrelated cards)."""

    def evaluate(self, prompt):
        from unittest import mock
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(prompt_retrieval, "STATE_ROOT", Path(tmp)), \
                mock.patch.object(prompt_retrieval, "readstate", None), \
                mock.patch("installation_health.note"), \
                mock.patch("read_before_code.select_rows", return_value=ROWS), \
                mock.patch("boswell_client.search", return_value={"results": ROWS}) as search:
            result = prompt_retrieval.evaluate({"session_id": "s-1", "prompt": prompt})
        return result, search

    def test_notification_only_prompt_does_not_search(self):
        result, search = self.evaluate(NOTIFICATION)
        self.assertIsNone(result)
        search.assert_not_called()

    def test_several_notifications_do_not_search(self):
        result, search = self.evaluate(NOTIFICATION + "\n" + NOTIFICATION)
        self.assertIsNone(result)
        search.assert_not_called()

    def test_human_words_beside_a_notification_are_the_only_query(self):
        human = "check the hook rollout on the work pc before release"
        result, search = self.evaluate(NOTIFICATION + "\n" + human)
        self.assertIsNotNone(result)
        self.assertEqual(search.call_args.args[0], human)

    def test_human_prompt_still_retrieves(self):
        human = "what did we decide about the local embedder for boswell search"
        result, search = self.evaluate(human)
        self.assertEqual(result, prompt_retrieval.memory_context(ROWS))
        self.assertEqual(search.call_args.args[0], human)


if __name__ == "__main__":
    unittest.main()
