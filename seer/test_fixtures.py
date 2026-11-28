"""Phase 0: every scenario yields consistent numbers across detect/localize/correlate
and the pipeline's verdict matches the scenario's ground truth."""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["SPLUNK_MOCK"] = "1"

from mcp_server import fixtures  # noqa: E402
from seer import actions  # noqa: E402
from seer.fsm import InvestigationMachine  # noqa: E402
from seer.ledger import verify_ledger  # noqa: E402

SCENARIOS = fixtures.list_scenarios()


class _ScenarioEnv:
    def __init__(self, name: str):
        self.name = name

    def __enter__(self):
        self._prev = os.environ.get("AGENTGUARD_SCENARIO")
        os.environ["AGENTGUARD_SCENARIO"] = self.name
        fixtures.reset_cache()
        return fixtures.load_scenario()

    def __exit__(self, *exc):
        if self._prev is None:
            os.environ.pop("AGENTGUARD_SCENARIO", None)
        else:
            os.environ["AGENTGUARD_SCENARIO"] = self._prev
        fixtures.reset_cache()


def _run(name: str):
    m = InvestigationMachine()
    result = m.run_to_completion(minutes=60, remediate=True, publish_hec=False)
    return m, result


class ScenarioFileTests(unittest.TestCase):
    def test_expected_scenarios_present(self):
        for name in ("tool_runtime_error", "tool_timeout", "latency_degradation", "healthy"):
            self.assertIn(name, SCENARIOS)

    def test_spans_form_trees(self):
        for name in SCENARIOS:
            sc = fixtures.load_scenario(name, now=time.time())
            ids = {s["span_id"] for s in sc.spans}
            for s in sc.spans:
                self.assertTrue(s.get("trace_id"))
                if s.get("parent_span_id"):
                    self.assertIn(s["parent_span_id"], ids, f"{name}: orphan span")
                if s["action_type"] == "tool":
                    self.assertTrue(s.get("tool_name"), f"{name}: tool span without tool_name")

    def test_expected_trace_ids_exist(self):
        for name in SCENARIOS:
            sc = fixtures.load_scenario(name, now=time.time())
            have = {s["trace_id"] for s in sc.spans}
            for tid in sc.expected.get("trace_ids") or []:
                self.assertIn(tid, have)

    def test_unknown_scenario_raises(self):
        with self.assertRaises(ValueError):
            fixtures.load_scenario("nope", now=time.time())


class MockFilteringTests(unittest.TestCase):
    def test_explain_failure_returns_only_that_trace(self):
        with _ScenarioEnv("tool_runtime_error") as sc:
            tid = sc.expected["trace_ids"][0]
            out = actions.explain_failure(tid)
            self.assertEqual({s["trace_id"] for s in out["spans"]}, {tid})
            self.assertEqual(len(out["spans"]), 2)  # agent + tool span
            self.assertEqual(len(out["failed_spans"]), 2)

    def test_search_failures_filters_agent_and_status(self):
        with _ScenarioEnv("tool_runtime_error"):
            rows = actions.search_failures(agent_name="cpu_monitor")["results"]
            self.assertTrue(rows)
            self.assertTrue(all(r["agent_name"] == "cpu_monitor" for r in rows))
            self.assertTrue(all(r["status"] in ("FAILED", "TIMEOUT") for r in rows))
            self.assertEqual(actions.search_failures(agent_name="memory_monitor")["results"], [])


class ConsistencyTests(unittest.TestCase):
    """Done-when: detect, localize and correlate agree in every scenario."""

    def test_steps_agree(self):
        for name in SCENARIOS:
            with self.subTest(scenario=name), _ScenarioEnv(name) as sc:
                m, result = _run(name)
                exp = sc.expected
                ctx = m.context
                if exp["verdict"] == "CLEAR":
                    self.assertEqual(result["state"], "DONE")
                    self.assertEqual(ctx.get("spiked_agents"), [])
                    continue

                agent = exp["agent_name"]
                self.assertEqual(ctx["focus_agent"], agent)

                # localize: unique failing (or slowest) traces == ground truth set
                self.assertEqual(len(ctx["trace_ids"]), len(set(ctx["trace_ids"])))
                self.assertIn(ctx["primary_trace_id"], exp["trace_ids"])
                if exp["error_type"]:
                    self.assertEqual(sorted(ctx["trace_ids"]), sorted(exp["trace_ids"]))
                else:
                    # latency: slowest traces lead with every degraded trace
                    n = len(exp["trace_ids"])
                    self.assertEqual(set(ctx["trace_ids"][:n]), set(exp["trace_ids"]))

                corr = ctx["correlation"]
                detect_row = next(
                    r for r in ctx["failure_rates"]["agents"] if r["agent_name"] == agent
                )
                rollup = next(r for r in corr["rollup"] if r["agent_name"] == agent)
                # detect and correlate see the same failure count and rate
                self.assertEqual(detect_row["failures"], rollup["failures"])
                self.assertEqual(float(detect_row["failure_rate"]), corr["failure_rate"])
                if exp["error_type"]:
                    # error rollup counts failing tool calls == failing traces
                    self.assertEqual(corr["error_count"], len(exp["trace_ids"]))


class GroundTruthTests(unittest.TestCase):
    """Done-when: the verdict names the true agent / error / tool."""

    def test_verdict_matches_expected(self):
        for name in SCENARIOS:
            with self.subTest(scenario=name), _ScenarioEnv(name) as sc:
                m, result = _run(name)
                exp = sc.expected
                v = result["verdict"] or {}
                self.assertEqual(result["state"], "DONE")
                self.assertEqual(v.get("status"), exp["verdict"])
                ok, errors = verify_ledger(m.ledger)
                self.assertTrue(ok, errors)
                if exp["verdict"] == "CLEAR":
                    continue
                self.assertEqual(v.get("agent_name"), exp["agent_name"])
                self.assertIn(v.get("primary_trace_id"), exp["trace_ids"])
                root = v.get("root_cause") or ""
                self.assertIn(exp["tool_name"], root)
                if exp["error_type"]:
                    self.assertIn(exp["error_type"], root)
                    self.assertEqual(v["correlation"]["top_error"]["tool_name"], exp["tool_name"])
                self.assertNotIn("'unknown'", (v.get("recommendation") or ""))

    def test_runtime_error_names_tool(self):
        with _ScenarioEnv("tool_runtime_error"):
            _, result = _run("tool_runtime_error")
            self.assertIn("psutil.cpu_percent", result["verdict"]["recommendation"])


if __name__ == "__main__":
    unittest.main()
