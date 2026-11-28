"""Phase 5: the HTML report shows the whole investigation, offline."""
from __future__ import annotations

import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["SPLUNK_MOCK"] = "1"

from seer.eval.cases import use_scenario  # noqa: E402
from seer.fsm import InvestigationMachine  # noqa: E402
from seer.report import render, write_report  # noqa: E402


def _run(scenario):
    with use_scenario(scenario):
        m = InvestigationMachine()
        m.run_to_completion(minutes=60, remediate=True, publish_hec=False)
    return m


class ReportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.m = _run("rag_stale_doc")
        cls.page = render(cls.m.ledger.dump())

    def test_sections_present(self):
        for heading in ("Verdict", "Steps", "Evidence chain", "Claims vs evidence", "Primary trace", "Remediation"):
            self.assertIn(f"<h2>{heading}", self.page)
        self.assertIn("Ledger verified", self.page)
        self.assertIn("auditor: grounded", self.page)

    def test_chain_and_documents_not_truncated(self):
        self.assertIn("kb/disk-policy@v2 #4", self.page)
        self.assertIn("Stale document", self.page)
        self.assertNotIn("… #…", self.page)

    def test_claims_link_to_rendered_spans(self):
        targets = set(re.findall(r'data-span="([^"]+)"', self.page))
        anchors = set(re.findall(r'id="span-([^"]+)"', self.page))
        self.assertTrue(targets)
        self.assertLessEqual(targets, anchors)

    def test_every_claim_row_rendered(self):
        claims = self.m.context["verdict"]["claims"]
        self.assertEqual(self.page.count("<tr class='r-supported'>"), len(claims))

    def test_diff_and_target(self):
        self.assertIn("demo.agents.rag_agent:search_kb", self.page)
        self.assertIn("@_agentguard_latest_versions", self.page)

    def test_self_contained(self):
        self.assertNotRegex(self.page, r'<(script|link|img)[^>]+(src|href)=')
        self.assertNotIn("http://", self.page)
        self.assertNotIn("https://", self.page)

    def test_escapes_untrusted_text(self):
        rows = self.m.ledger.dump()
        rows[-1] = {**rows[-1], "detail": "<script>alert(1)</script>"}
        page = render(rows)
        self.assertNotIn("<script>alert(1)</script>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_tampered_ledger_flagged(self):
        rows = self.m.ledger.dump()
        rows[2] = {**rows[2], "detail": "edited after the fact"}
        self.assertIn("FAILED verification", render(rows))

    def test_clear_run_and_file_output(self):
        m = _run("healthy")
        with tempfile.TemporaryDirectory() as tmp:
            led = Path(tmp) / "run.jsonl"
            m.ledger.path = led
            for e in m.ledger.dump():
                with led.open("a") as fh:
                    import json

                    fh.write(json.dumps(e) + "\n")
            out = write_report(led, Path(tmp) / "r.html")
            page = out.read_text()
        self.assertIn("s-CLEAR", page)
        self.assertIn("No code edit proposed", page)


if __name__ == "__main__":
    unittest.main()
