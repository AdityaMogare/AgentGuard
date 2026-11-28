"""SDK span decorators: kinds, retrieval/LLM attributes, code location, redaction."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import agentguard  # noqa: E402
from agentguard import trace_agent, trace_llm, trace_retrieval, trace_tool  # noqa: E402
from agentguard.exporters.base import SpanExporter  # noqa: E402


class Capture(SpanExporter):
    def __init__(self):
        self.events = []

    def export(self, event):
        self.events.append(event)


def run(fn, *args, redact=None, **kwargs):
    cap = Capture()
    client = agentguard.configure(enable_splunk=False, enable_backend=False, exporters=[cap], redact=redact)
    try:
        fn(*args, **kwargs)
    except Exception:
        pass
    client.queue.join()
    return cap.events


DOCS = [
    {"doc_id": "kb/a", "version": 2, "score": 0.9, "text": "A is 90%."},
    {"doc_id": "kb/a", "version": 1, "score": 0.4, "text": "A is 80%."},
]


@trace_retrieval("kb.search")
def search(query, top_k=2):
    return DOCS[:top_k]


@trace_llm(model="gpt-4o-mini", name="llm.answer")
def answer(prompt, context):
    return {"completion": "A is 90%.", "finish_reason": "stop"}


@trace_tool("apply")
def apply(v):
    raise ValueError("nope")


@trace_agent("tester", action_type="act")
def agent():
    docs = search("what is A?")
    answer(prompt="Q: what is A?", context=docs[:1])
    apply(90)


class TracerTests(unittest.TestCase):
    def test_kinds_and_tree(self):
        events = run(agent)
        by_kind = {e["span_kind"]: e for e in events}
        self.assertEqual(set(by_kind), {"agent", "retrieval", "llm", "tool"})
        root = by_kind["agent"]
        self.assertIsNone(root["parent_span_id"])
        for kind in ("retrieval", "llm", "tool"):
            self.assertEqual(by_kind[kind]["parent_span_id"], root["span_id"])
            self.assertEqual(by_kind[kind]["trace_id"], root["trace_id"])
            self.assertEqual(by_kind[kind]["agent_name"], "tester")
        self.assertEqual(by_kind["tool"]["status"], "FAILED")
        self.assertEqual(by_kind["tool"]["error_type"], "ValueError")
        self.assertEqual(root["status"], "FAILED")

    def test_retrieval_attributes(self):
        r = next(e for e in run(agent) if e["span_kind"] == "retrieval")
        a = r["attributes"]
        self.assertEqual(a["query"], "what is A?")
        self.assertEqual([(d["doc_id"], d["version"], d["rank"]) for d in a["documents"]],
                         [("kb/a", 2, 1), ("kb/a", 1, 2)])
        self.assertEqual(a["documents"][0]["snippet"], "A is 90%.")

    def test_llm_attributes_and_tokens(self):
        llm = next(e for e in run(agent) if e["span_kind"] == "llm")
        a = llm["attributes"]
        self.assertEqual(a["context_doc_ids"], ["kb/a@v2"])
        self.assertEqual(a["completion"], "A is 90%.")
        self.assertEqual(a["finish_reason"], "stop")
        self.assertGreater(llm["prompt_tokens"], 0)
        self.assertGreater(llm["completion_tokens"], 0)
        self.assertEqual(llm["output"], "A is 90%.")

    def test_code_location(self):
        tool = next(e for e in run(agent) if e["span_kind"] == "tool")
        self.assertTrue(tool["code_function"].endswith(":apply"))
        self.assertTrue(tool["code_filepath"].endswith("test_tracer.py"))

    def test_redact_scrubs_and_drops(self):
        def scrub(event):
            if event["span_kind"] == "agent":
                return None
            event["attributes"].pop("prompt", None)
            return event

        events = run(agent, redact=scrub)
        self.assertNotIn("agent", {e["span_kind"] for e in events})
        llm = next(e for e in events if e["span_kind"] == "llm")
        self.assertNotIn("prompt", llm["attributes"])

    @classmethod
    def tearDownClass(cls):
        agentguard.configure(enable_splunk=False, enable_backend=False)


if __name__ == "__main__":
    unittest.main()
