"""Phase 1: claim-checking auditor + accuracy eval."""
from __future__ import annotations

import contextlib
import copy
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["SPLUNK_MOCK"] = "1"

from seer.claims import EvidenceIndex, check_claim, check_prose  # noqa: E402
from seer.eval.cases import (  # noqa: E402
    MUTANTS,
    REVIEW_FABRICATION,
    build_cases,
    investigation_context,
    use_scenario,
)
from seer.verdict import audit_analysis, write_analysis  # noqa: E402


def _ctx(scenario: str = "tool_runtime_error"):
    with use_scenario(scenario) as sc:
        return sc, investigation_context(sc)


class WriterClaimsTests(unittest.TestCase):
    def test_regression_claims_cite_the_failing_span(self):
        sc, ctx = _ctx()
        a = write_analysis(ctx)
        by_type = {c["type"]: c for c in a["claims"] if c["type"] != "count"}
        self.assertEqual(by_type["tool"]["value"], "psutil.cpu_percent")
        self.assertEqual(by_type["error_type"]["value"], "RuntimeError")
        span_id = by_type["tool"]["cite"].split(":", 1)[1]
        span = next(s for s in ctx["span_tree"]["spans"] if s["span_id"] == span_id)
        self.assertEqual(span["status"], "FAILED")
        self.assertEqual(span["tool_name"], "psutil.cpu_percent")
        fields = {c["field"] for c in a["claims"] if c["type"] == "count"}
        self.assertEqual(fields, {"error_count", "failure_rate"})

    def test_degrading_claims(self):
        _, ctx = _ctx("latency_degradation")
        a = write_analysis(ctx)
        self.assertEqual(a["status"], "DEGRADING")
        fields = {c.get("field") or c["type"] for c in a["claims"]}
        self.assertEqual(fields, {"agent", "tool", "p95_latency", "anomaly_count"})

    def test_correct_analysis_is_grounded(self):
        for scenario in ("tool_runtime_error", "tool_timeout", "latency_degradation"):
            with self.subTest(scenario=scenario):
                _, ctx = _ctx(scenario)
                audit = audit_analysis(write_analysis(ctx), evidence=ctx)
                self.assertTrue(audit["ok"], audit["notes"])
                self.assertEqual(audit["claim_summary"]["supported"], len(audit["claims"]))


class ClaimCheckTests(unittest.TestCase):
    def setUp(self):
        self.sc, self.ctx = _ctx()
        self.idx = EvidenceIndex.from_context(self.ctx)
        self.trace = self.ctx["primary_trace_id"]

    def test_results(self):
        cases = [
            ({"type": "agent", "value": "cpu_monitor", "cite": f"trace:{self.trace}"}, "supported"),
            ({"type": "agent", "value": "disk_monitor", "cite": f"trace:{self.trace}"}, "contradicted"),
            ({"type": "agent", "value": "cpu_monitor", "cite": "trace:nope"}, "unresolved"),
            ({"type": "agent", "value": "cpu_monitor", "cite": None}, "uncited"),
            ({"type": "count", "field": "error_count", "value": 6, "cite": "spl:error_rollup"}, "supported"),
            ({"type": "count", "field": "error_count", "value": 7, "cite": "spl:error_rollup"}, "contradicted"),
            ({"type": "count", "field": "made_up", "value": 1, "cite": "spl:correlation"}, "contradicted"),
            ({"type": "tool", "value": "psutil.cpu_percent", "cite": "spl:correlation"}, "supported"),
            ({"type": "error_type", "value": "RuntimeError", "cite": "spl:error_rollup"}, "supported"),
            ({"type": "error_type", "value": "KeyError", "cite": "spl:error_rollup"}, "contradicted"),
            ({"type": "agent", "value": "cpu_monitor", "cite": "span:0000000000000000"}, "unresolved"),
        ]
        for claim, want in cases:
            with self.subTest(claim=claim):
                self.assertEqual(check_claim(claim, self.idx)["result"], want)

    def test_numeric_tolerance(self):
        fr = self.ctx["correlation"]["failure_rate"]
        ok = {"type": "count", "field": "failure_rate", "value": fr + 0.001, "cite": "spl:correlation"}
        bad = {"type": "count", "field": "failure_rate", "value": fr + 1, "cite": "spl:correlation"}
        self.assertEqual(check_claim(ok, self.idx)["result"], "supported")
        self.assertEqual(check_claim(bad, self.idx)["result"], "contradicted")

    def test_prose_must_be_backed(self):
        claims = [
            {"type": "agent", "value": "cpu_monitor", "cite": f"trace:{self.trace}"},
            {"type": "count", "field": "error_count", "value": 6, "cite": "spl:error_rollup"},
        ]
        self.assertEqual(check_prose("Agent 'cpu_monitor' had 6 failing calls.", claims, self.idx), [])
        issues = check_prose(
            "cpu_monitor and memory_monitor had 9 failing calls; KeyError in redis.get.",
            claims,
            self.idx,
        )
        joined = " | ".join(issues)
        for needle in ("memory_monitor", "KeyError", "redis.get", "'9 failing'"):
            self.assertIn(needle, joined)


class FabricationTests(unittest.TestCase):
    """Done-when: the review's made-up explanation is rejected, each problem named."""

    def test_review_fabrication_rejected_with_reasons(self):
        _, ctx = _ctx()
        audit = audit_analysis(copy.deepcopy(REVIEW_FABRICATION), evidence=ctx)
        self.assertFalse(audit["ok"])
        for needle in ("no structured claims", "TimeoutError", "postgres.query", "memory_monitor", "500"):
            self.assertIn(needle, audit["notes"])

    def test_paging_on_clear_rejects_run(self):
        _, ctx = _ctx("healthy")
        a = write_analysis(ctx)
        a["status"] = "REGRESSION"
        audit = audit_analysis(a, evidence=ctx)
        self.assertFalse(audit["ok"])
        self.assertTrue(audit["reject_run"])


class EvalTests(unittest.TestCase):
    """Done-when: every planted mistake caught, every correct explanation kept."""

    def test_every_mutant_kind_caught_in_every_scenario(self):
        from mcp_server import fixtures

        for scenario in fixtures.list_scenarios():
            cases = build_cases(scenario)
            self.assertGreaterEqual(len(cases), 2 + len(MUTANTS) - 2)  # chain-only mutants may not apply
            for case in cases:
                with self.subTest(scenario=scenario, case=case.name):
                    audit = audit_analysis(case.analysis, evidence=case.context)
                    self.assertEqual(audit["ok"], case.should_pass, audit["notes"])

    def test_eval_cli_passes(self):
        from seer.eval.__main__ import main

        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            out = Path(tmp) / "report.json"
            self.assertEqual(main(["--json", "--out", str(out)]), 0)
            self.assertTrue(out.exists())


if __name__ == "__main__":
    unittest.main()
