"""Optional offline acceptance against the actual server's pure warm serializer.

Set BOSWELL_TEST_STARTUP_SOURCE to app.py in the local candidate. Only selected
pure functions/literal constants are compiled: never import the application,
read credentials, open a database or call a service. Ordinary standalone Hooks
tests skip this cross-repository acceptance check when that input is absent.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import re
import sys
import unittest
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import codex_dispatcher as dispatcher
from test_work_state_orientation import TENANT, startup_payload


class WorkStateServerContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source_path = os.environ.get("BOSWELL_TEST_STARTUP_SOURCE")
        if not source_path:
            raise unittest.SkipTest("cross-repository acceptance requires BOSWELL_TEST_STARTUP_SOURCE")
        raw = Path(source_path).read_bytes()
        cls.source_hash = hashlib.sha256(raw).hexdigest()
        tree = ast.parse(raw.decode("utf-8-sig"))
        functions = {"_startup_clip", "_startup_time", "_startup_task", "_refresh_thin_startup_work_state",
                     "_build_warm_startup_payload", "_fit_warm_startup_response"}
        constants = {"WARM_EMOTIONAL_FRESHNESS_DAYS", "WARM_STARTUP_MAX_CHARS"}
        nodes = []
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in functions:
                nodes.append(node)
            elif isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in constants for t in node.targets):
                ast.literal_eval(node.value)
                nodes.append(node)
        if len(nodes) != len(functions) + len(constants):
            raise AssertionError("Server serializer contract changed: inspect the exact pure dependency set")
        cls.server = {"json": json, "re": re, "datetime": datetime}
        # Deliberately compile the inspected pure dependency set, not the app module.
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source_path), "exec"), cls.server)  # noqa: S102

    def test_actual_server_warm_serializer_to_real_hooks_projection(self):
        cases = 0
        for tenant in (TENANT, "10000000-0000-4000-8000-000000000002"):
            for total in (0, 7, 100):
                for size in (20, 2500, 5000):
                    for attention in (False, True):
                        payload = startup_payload(tenant=tenant, total=total)
                        work = payload["work_state"]
                        if attention:
                            work["projection"]["status"] = "attention_required"
                            work["projection"]["integrity_counts"]["unknown_task_count"] = 1
                            work["projection"]["errors"] = [{"code": "TASK_STATUS_UNKNOWN", "tenant_id": tenant}]
                        original = copy.deepcopy(work)
                        with self.subTest(tenant=tenant, total=total, size=size, attention=attention):
                            response = self.server["_build_warm_startup_payload"](
                                timestamp="2026-09-07T00:00:00Z", local_time="synthetic",
                                sacred_manifest={"identity": "s" * size}, bootloader=[], recent_thread=[],
                                backlog=work["unfinished_tasks"], my_tasks=[], expiring_bookmarks=[],
                                relevant_memories=[], context=None, work_state=work,
                                degraded_components=[{"component": "work_state", "reason": "attention_required"}]
                                if attention else [],
                            )
                            response = self.server["_fit_warm_startup_response"](response)
                            cached = copy.deepcopy(response)
                            text = dispatcher._orientation(response)
                            result = json.loads(text.split("\n", 1)[1])["work_state"]
                            self.assertEqual(result["summary"]["unfinished_count"], total)
                            self.assertEqual(result["summary"]["unfinished_returned"], len(result["unfinished_tasks"]))
                            self.assertEqual(result["projection"]["scope"]["tenant_id"], tenant)
                            self.assertEqual(result["projection"]["status"], "attention_required" if attention else "ok")
                            self.assertLessEqual(len(text), 8000)
                            self.assertEqual(response, cached)
                            self.assertEqual(work, original)
                            cases += 1
        self.assertEqual(cases, 36)


if __name__ == "__main__":
    unittest.main()
