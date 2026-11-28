"""Phase 8: anyone holding a ledger can re-run the audit, on any explanation."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["SPLUNK_MOCK"] = "1"

from seer.eval.cases import use_scenario  # noqa: E402
from seer.fsm import InvestigationMachine  # noqa: E402
from seer.replay import context_from_ledger, reaudit  # noqa: E402


def _ledger(scenario):
    with use_scenario(scenario):
        m = InvestigationMachine()
        m.run_to_completion(minutes=60, remediate=False, publish_hec=False)
    return m.ledger.dump()


class ReplayTests(unittest.TestCase):
    def test_sealed_explanation_reaudits_clean_for_every_failing_scenario(self):
        for scenario in ("tool_runtime_error", "tool_timeout", "latency_degradation", "rag_stale_doc"):
            with self.subTest(scenario=scenario):
                out = reaudit(_ledger(scenario))
                self.assertTrue(out["ledger_ok"])
                self.assertTrue(out["audit"]["ok"], out["audit"]["notes"])
                s = out["audit"]["claim_summary"]
                self.assertEqual(s["supported"], len(out["audit"]["claims"]))

    def test_override_is_checked(self):
        rows = _ledger("rag_stale_doc")
        out = reaudit(rows, root_cause="config.apply_threshold raised TimeoutError calling the disk API.")
        self.assertFalse(out["audit"]["ok"])
        self.assertIn("TimeoutError", out["audit"]["notes"])
        # A prose-only override keeps the sealed claims, so it is checked for
        # unbacked mentions — not for what it leaves out. Omissions are caught
        # when the claims themselves drop the chain (see eval: blames_tool_only).
        omits = reaudit(rows, root_cause="Agent 'rag_agent' failed with ValueError in tool 'config.apply_threshold'.")
        self.assertTrue(omits["audit"]["ok"])

    def test_tampered_ledger_reported(self):
        rows = _ledger("tool_timeout")
        rows[1] = {**rows[1], "detail": "edited"}
        self.assertFalse(reaudit(rows)["ledger_ok"])

    def test_context_has_evidence(self):
        ctx, analysis = context_from_ledger(_ledger("rag_stale_doc"))
        self.assertTrue(ctx["span_tree"]["spans"])
        self.assertIsNotNone(ctx["evidence_chain"]["stale_document"])
        self.assertTrue(analysis["claims"])
        self.assertNotIn("result", analysis["claims"][0])


if __name__ == "__main__":
    unittest.main()
