"""Phase 3: evidence chain from failing tool → LLM → retrieval."""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "sdk"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

os.environ["SPLUNK_MOCK"] = "1"

from seer.chain import build_chain, parse_ref  # noqa: E402
from tracestore.fixture import load_scenario  # noqa: E402


def _trace(sc, trace_id):
    return [s for s in sc.spans if s["trace_id"] == trace_id]


class ChainTests(unittest.TestCase):
    def test_parse_ref(self):
        self.assertEqual(parse_ref("kb/disk-policy@v1"), ("kb/disk-policy", 1))
        self.assertEqual(parse_ref("plain"), ("plain", None))

    def test_stale_doc_chain(self):
        sc = load_scenario("rag_stale_doc", now=time.time())
        chain = build_chain(_trace(sc, sc.expected["trace_ids"][0]))
        self.assertEqual([l["kind"] for l in chain["links"]], ["tool", "llm", "retrieval"])
        self.assertEqual(chain["links"][0]["name"], "config.apply_threshold")
        st = chain["stale_document"]
        self.assertEqual(st["used"], "kb/disk-policy@v1")
        self.assertEqual(st["current"], "kb/disk-policy@v2")
        self.assertEqual((st["used_rank"], st["current_rank"]), (1, 4))

    def test_healthy_rag_trace_has_no_chain(self):
        sc = load_scenario("rag_stale_doc", now=time.time())
        ok = next(s["trace_id"] for s in sc.spans if s["agent_name"] == "rag_agent" and s["status"] == "SUCCESS")
        self.assertIsNone(build_chain(_trace(sc, ok)))

    def test_plain_tool_failure_has_no_stale_doc(self):
        sc = load_scenario("tool_runtime_error", now=time.time())
        chain = build_chain(_trace(sc, sc.expected["trace_ids"][0]))
        self.assertEqual([l["kind"] for l in chain["links"]], ["tool"])
        self.assertIsNone(chain["stale_document"])

    def test_live_demo_agent_spans_build_the_same_chain(self):
        """The real SDK + demo agent emit spans the chain builder understands,
        with the same shape as the fixture."""
        import agentguard
        from agentguard.exporters.base import SpanExporter
        from demo.agents import rag_agent

        class Capture(SpanExporter):
            def __init__(self):
                self.events = []

            def export(self, event):
                self.events.append(event)

        cap = Capture()
        client = agentguard.configure(enable_splunk=False, enable_backend=False, exporters=[cap])
        rag_agent.FAULT = "stale_doc"
        try:
            rag_agent.rag_cycle()
        except ValueError:
            pass
        finally:
            rag_agent.FAULT = "none"
        client.queue.join()
        agentguard.configure(enable_splunk=False, enable_backend=False)

        chain = build_chain(cap.events)
        self.assertEqual(chain["stale_document"]["used"], "kb/disk-policy@v1")
        sc = load_scenario("rag_stale_doc", now=time.time())
        fixture_keys = set(sc.spans[0]) - {"timestamp"}
        live_keys = set(cap.events[0]) - {"timestamp", "prompt_tokens", "completion_tokens", "cost"}
        self.assertEqual(fixture_keys, live_keys)
        kinds = lambda spans: sorted(s["span_kind"] for s in spans)  # noqa: E731
        self.assertEqual(kinds(cap.events), kinds(_trace(sc, sc.expected["trace_ids"][0])))


if __name__ == "__main__":
    unittest.main()
