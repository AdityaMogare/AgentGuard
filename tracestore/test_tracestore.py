"""TraceStore selection + the SPL the Splunk store sends (no live Splunk needed)."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tracestore  # noqa: E402
from tracestore import splunk  # noqa: E402


class StoreSelectionTests(unittest.TestCase):
    def _name(self, **env):
        with mock.patch.dict(os.environ, env, clear=False):
            for k in ("AGENTGUARD_STORE", "SPLUNK_MOCK"):
                if k not in env:
                    os.environ.pop(k, None)
            return tracestore.store_name()

    def test_defaults(self):
        self.assertEqual(self._name(SPLUNK_MOCK="1"), "fixture")
        self.assertEqual(self._name(SPLUNK_MOCK="0"), "splunk")
        self.assertEqual(self._name(AGENTGUARD_STORE="django", SPLUNK_MOCK="0"), "postgres")
        self.assertEqual(self._name(AGENTGUARD_STORE="fixture", SPLUNK_MOCK="0"), "fixture")

    def test_unknown_store(self):
        with mock.patch.dict(os.environ, {"AGENTGUARD_STORE": "nope"}):
            with self.assertRaises(ValueError):
                tracestore.get_store()

    def test_call_captures_errors(self):
        class Broken:
            name = "broken"

            def describe(self, method, **kw):
                return {"store": "broken", "query": "q"}

            def search(self, **kw):
                raise RuntimeError("down")

        res = tracestore.call(Broken(), "search", limit=1)
        self.assertEqual(res["rows"], [])
        self.assertIn("down", res["error"])
        self.assertEqual(res["query"], "q")


class SplunkSplTests(unittest.TestCase):
    def setUp(self):
        self.sent = []
        patcher = mock.patch.object(
            splunk.splunk_client, "run_search",
            side_effect=lambda spl, count=50: (self.sent.append(spl) or [], "splunk"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        mltk = mock.patch.object(splunk.splunk_client, "check_mltk_installed", return_value=False)
        mltk.start()
        self.addCleanup(mltk.stop)
        self.store = splunk.SplunkStore()

    def test_search_groups_statuses(self):
        self.store.search(agent="cpu_monitor", statuses=("FAILED", "TIMEOUT"), minutes=60, limit=50)
        spl = self.sent[-1]
        self.assertIn('agent_name="cpu_monitor"', spl)
        self.assertIn('(status="FAILED" OR status="TIMEOUT")', spl)
        self.assertIn("earliest=-60m", spl)
        self.assertTrue(spl.endswith("| head 50"))

    def test_trace_has_no_time_bound(self):
        self.store.trace("abc", limit=20)
        self.assertIn('trace_id="abc"', self.sent[-1])
        self.assertNotIn("earliest=", self.sent[-1])

    def test_correlation_window_is_absolute(self):
        self.store.correlation_rollup(agent="x", earliest=1000.2, latest=1000.5)
        self.assertIn("earliest=1000 latest=1002", self.sent[-1])  # min 1s window

    def test_baseline_anomaly_spl_keeps_agent_name(self):
        self.store.anomalies(agent=None, minutes=60)
        spl = self.sent[-1]
        self.assertIn("by _time agent_name", spl)
        self.assertIn("table _time agent_name", spl)
        self.assertIn("2*baseline_latency", spl)
        self.assertEqual(self.store.anomaly_engine(), "baseline")

    def test_describe_matches_sent(self):
        kw = {"agent": "x", "earliest": 1000.0, "latest": 4600.0}
        self.store.error_rollup(**kw)
        self.assertEqual(self.store.describe("error_rollup", **kw)["query"], self.sent[-1])


if __name__ == "__main__":
    unittest.main()
