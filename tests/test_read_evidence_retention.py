"""Read-evidence retention regressions using synthetic, isolated session files."""
from __future__ import annotations

import json
import random
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import codex_dispatcher as dispatcher
import session_state


class ReadEvidenceRetentionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.state_patch = mock.patch.object(
            session_state, "STATE_ROOT", Path(self.temp.name) / "sessions"
        )
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)
        self.capture_patch = mock.patch.object(dispatcher.transcript_spool, "capture")
        self.capture_patch.start()
        self.addCleanup(self.capture_patch.stop)
        self.network_patch = mock.patch.object(
            dispatcher.boswell_client, "_request",
            side_effect=AssertionError("No live network calls in these fixtures"),
        )
        self.network_patch.start()
        self.addCleanup(self.network_patch.stop)

    def orient(self, sid: str, evidence: list[str] | None = None) -> None:
        session_state.save_startup_cache(
            sid, {"sacred_manifest": {"identity": "Synthetic tenant"}}
        )
        session_state.save(sid, {
            "startup_loaded": True,
            "last_heartbeat": time.time(),
            "boswell_read_tokens": evidence or [],
        })

    @staticmethod
    def saturated() -> list[str]:
        return [format(index, "064x") for index in range(1000)]

    @staticmethod
    def read_event(sid: str, text: str) -> dict:
        return {
            "session_id": sid,
            "tool_name": "mcp__codex_apps__boswell___atlas__boswell_atlas_boswell_recall",
            "tool_input": {"hash": "a" * 64},
            "tool_response": {
                "content": [{"type": "text", "text": text}],
                "isError": False,
            },
        }

    def read(self, sid: str, text: str) -> None:
        dispatcher._post_tool(self.read_event(sid, text))

    @staticmethod
    def verdict(sid: str, words: str = "manifest sandbox") -> dict | None:
        return dispatcher._pre_tool({
            "session_id": sid,
            "tool_name": "mcp__codex_apps__boswell___atlas__boswell_atlas_boswell_commit",
            "tool_input": {"message": "CORRECTION: " + words},
        })

    def assert_denied(self, sid: str, words: str = "manifest sandbox") -> None:
        result = self.verdict(sid, words)
        self.assertIsNotNone(result)
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_successful_recall_survives_a_saturated_legacy_session(self) -> None:
        self.orient("long-session", self.saturated())
        self.read("long-session", "The manifest sandbox needs explicit approval.")
        self.assertIsNone(self.verdict("long-session"))

    def test_fresh_matching_read_still_allows_the_guarded_write(self) -> None:
        self.orient("fresh")
        self.read("fresh", "The manifest sandbox needs explicit approval.")
        self.assertIsNone(self.verdict("fresh"))

    def test_no_read_still_denies_the_guarded_write(self) -> None:
        self.orient("unread")
        self.assert_denied("unread")

    def test_unrelated_read_still_denies_the_guarded_write(self) -> None:
        self.orient("unrelated", self.saturated())
        self.read("unrelated", "Orchard harvest fruit baskets.")
        self.assert_denied("unrelated")

    def test_generic_words_are_not_sufficient_evidence(self) -> None:
        self.orient("generic")
        self.read("generic", "corrected owner ownership content memory")
        self.assert_denied("generic", "owner ownership content memory")

    def test_one_matching_substantive_word_is_not_sufficient(self) -> None:
        self.orient("one-word")
        self.read("one-word", "manifest")
        self.assert_denied("one-word")

    def test_one_session_cannot_borrow_another_sessions_read(self) -> None:
        self.orient("tenant-a", self.saturated())
        self.orient("tenant-b", self.saturated())
        self.read("tenant-a", "manifest sandbox")
        self.assert_denied("tenant-b")
        self.assertEqual(
            session_state.load("tenant-b")["boswell_read_tokens"], self.saturated()
        )

    def test_matching_words_do_not_substitute_for_startup_continuity(self) -> None:
        session_state.save("unoriented", {
            "startup_loaded": True, "boswell_read_tokens": ["manifest", "sandbox"]
        })
        self.assert_denied("unoriented")
        session_state.save_startup_cache("unoriented", {"synthetic": True})
        session_state.save("unoriented", {
            "startup_loaded": False, "boswell_read_tokens": ["manifest", "sandbox"]
        })
        self.assert_denied("unoriented")

    @mock.patch.object(dispatcher.boswell_client, "search")
    def test_admitted_prompt_evidence_survives_saturation(self, search: mock.Mock) -> None:
        self.orient("prompt", self.saturated())
        search.return_value = {"results": [{
            "message": "Standing guidance",
            "content": "The manifest sandbox needs explicit approval.",
            "blob_hash": "b" * 64,
            "content_type": "methodology",
            "distance": 0.42,
        }]}
        result = dispatcher._user_prompt({
            "session_id": "prompt", "prompt": "Check the standing guidance for this task",
        })
        self.assertIn("RELEVANT MEMORIES", result["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(self.verdict("prompt"))

    @mock.patch.object(dispatcher.boswell_client, "search")
    def test_filtered_prompt_results_do_not_supply_evidence(self, search: mock.Mock) -> None:
        self.orient("filtered")
        search.return_value = {"results": [{
            "message": "manifest sandbox", "content": "manifest sandbox",
            "blob_hash": "c" * 64, "content_type": "credential", "distance": 0.20,
        }]}
        self.assertIsNone(dispatcher._user_prompt({
            "session_id": "filtered", "prompt": "Check the manifest sandbox standing rules",
        }))
        self.assert_denied("filtered")
        self.assertEqual(session_state.load("filtered")["boswell_read_tokens"], [])

    @mock.patch.object(dispatcher.boswell_client, "search")
    def test_empty_prompt_retrieval_preserves_existing_recency(self, search: mock.Mock) -> None:
        prior = ["zulu", "yellow", "alpha"]
        self.orient("empty-prompt", prior)
        search.return_value = {"results": []}
        dispatcher._user_prompt({
            "session_id": "empty-prompt", "prompt": "Find the current task context please",
        })
        self.assertEqual(session_state.load("empty-prompt")["boswell_read_tokens"], prior)

    def test_non_read_tool_does_not_supply_evidence(self) -> None:
        self.orient("not-read")
        event = self.read_event("not-read", "manifest sandbox")
        event["tool_name"] = "mcp__example__echo"
        dispatcher._post_tool(event)
        self.assert_denied("not-read")

    def test_explicit_response_aliases_retain_new_evidence(self) -> None:
        for response_key in ("tool_response", "tool_result", "response"):
            with self.subTest(response_key=response_key):
                self.orient("aliases", self.saturated())
                event = self.read_event("aliases", "manifest sandbox")
                event[response_key] = event.pop("tool_response")
                dispatcher._post_tool(event)
                self.assertIsNone(self.verdict("aliases"))

    def test_repeated_reads_do_not_grow_or_reorder_the_evidence(self) -> None:
        self.orient("repeat", self.saturated())
        self.read("repeat", "zebra yellow manifest sandbox")
        first = session_state.load("repeat")["boswell_read_tokens"]
        self.read("repeat", "zebra yellow manifest sandbox")
        self.assertEqual(session_state.load("repeat")["boswell_read_tokens"], first)
        self.assertLessEqual(len(first), 1000)
        self.assertEqual(len(first), len(set(first)))
        self.assertTrue({"zebra", "yellow", "manifest", "sandbox"} <= set(first))

    def test_oversized_fresh_batch_is_bounded_without_legacy_starvation(self) -> None:
        self.orient("large-legacy", self.saturated())
        self.orient("large-fresh")
        query = " ".join(f"term{index:04d}" for index in range(1500))
        retained = []
        for sid in ("large-legacy", "large-fresh"):
            event = self.read_event(sid, "Synthetic search result")
            event["tool_name"] = "mcp__boswell__boswell_search"
            event["tool_input"] = {"query": query}
            incoming = session_state.tokens(
                json.dumps(event["tool_input"]) + " " + dispatcher._response_text(event)
            )
            self.assertGreater(len(incoming), 1000)
            dispatcher._post_tool(event)
            result = session_state.load(sid)["boswell_read_tokens"]
            self.assertEqual(len(result), 1000)
            self.assertEqual(len(set(result)), 1000)
            self.assertTrue(set(result) <= incoming)
            retained.append(result)
        self.assertEqual(retained[0], retained[1])

    def test_generated_read_sequences_preserve_bounded_recent_evidence(self) -> None:
        """Seeded generated sequences check membership, order and bounds, not just no-crash."""
        rng = random.Random(20260906)
        vocabulary = [f"term{index:04d}" for index in range(2400)]
        self.orient("generated", self.saturated())
        for iteration in range(200):
            with self.subTest(iteration=iteration):
                previous = session_state.load("generated")["boswell_read_tokens"]
                text = " ".join(rng.sample(vocabulary, rng.randint(1, 160)))
                event = self.read_event("generated", text)
                incoming = session_state.tokens(
                    json.dumps(event["tool_input"], ensure_ascii=False)
                    + " " + dispatcher._response_text(event)
                )
                dispatcher._post_tool(event)
                retained = session_state.load("generated")["boswell_read_tokens"]
                self.assertLessEqual(len(retained), 1000)
                self.assertEqual(len(retained), len(set(retained)))
                self.assertTrue(incoming <= set(retained))
                self.assertTrue(set(retained) <= set(previous) | incoming)
                recent = retained[:len(incoming)]
                self.assertEqual(set(recent), incoming)
                older = [token for token in retained if token not in incoming]
                prior_older = [token for token in previous if token not in incoming]
                self.assertEqual(older, prior_older[:len(older)])


if __name__ == "__main__":
    unittest.main()
