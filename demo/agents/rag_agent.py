#!/usr/bin/env python3
"""Demo RAG agent: retrieval → LLM → tool, instrumented end to end.

Answers "what is the disk usage alert threshold?" from a tiny knowledge base,
then applies the threshold through a config tool.

Faults (``--fault``):
  none        correct: retrieves kb/disk-policy@v2 (90%), apply succeeds
  stale_doc   the search index still boosts the archived kb/disk-policy@v1
              (80%); the LLM faithfully answers 80% and config.apply_threshold
              rejects it (ValueError: below the 85% policy minimum)
  tool_timeout config.apply_threshold times out

    python demo/agents/rag_agent.py --fault stale_doc --runs 10 --backend-only
    python demo/agents/rag_agent.py --fault none --stdout     # print spans, export nothing
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk"))

import agentguard  # noqa: E402
from agentguard import trace_agent, trace_llm, trace_retrieval, trace_tool  # noqa: E402
from agentguard.exporters.base import SpanExporter  # noqa: E402

QUESTION = "What is the disk usage alert threshold?"
POLICY_MIN = 85

KB = [
    {
        "doc_id": "kb/disk-policy",
        "version": 2,
        "source": "policies/disk.md",
        "text": "Disk usage alert threshold is 90%. Values below the 85% minimum are rejected.",
    },
    {
        "doc_id": "kb/disk-policy",
        "version": 1,
        "source": "policies/archive/disk-2023.md",
        "text": "Disk usage alert threshold is 80%.",
    },
    {
        "doc_id": "kb/alerts",
        "version": 3,
        "source": "runbooks/alerts.md",
        "text": "Alerts page the on-call engineer when a threshold is crossed.",
    },
    {
        "doc_id": "kb/cpu-policy",
        "version": 2,
        "source": "policies/cpu.md",
        "text": "CPU usage alert threshold is 85%.",
    },
]

FAULT = "none"

# Scores per fault mode: a stale index ranks the archived v1 above the current v2.
SCORES = {
    "none": {("kb/disk-policy", 2): 0.88, ("kb/disk-policy", 1): 0.52, ("kb/alerts", 3): 0.47, ("kb/cpu-policy", 2): 0.41},
    "stale_doc": {("kb/disk-policy", 1): 0.82, ("kb/alerts", 3): 0.61, ("kb/cpu-policy", 2): 0.55, ("kb/disk-policy", 2): 0.41},
}


@trace_retrieval("kb.search")
def search_kb(query: str, top_k: int = 4) -> list:
    scores = SCORES["stale_doc" if FAULT == "stale_doc" else "none"]
    ranked = sorted(KB, key=lambda d: scores[(d["doc_id"], d["version"])], reverse=True)
    return [{**d, "score": scores[(d["doc_id"], d["version"])]} for d in ranked[:top_k]]


@trace_llm(model="stub-extractor", name="llm.answer")
def answer(prompt: str, context: list) -> dict:
    """Stand-in for an LLM that answers strictly from its context."""
    match = re.search(r"(\d+)%", context[0]["text"]) if context else None
    value = match.group(1) if match else "unknown"
    return {"completion": f"The disk usage alert threshold is {value}%.", "finish_reason": "stop"}


@trace_tool("config.apply_threshold")
def apply_threshold(threshold: int) -> dict:
    if FAULT == "tool_timeout":
        time.sleep(0.05)
        raise TimeoutError("config service did not respond")
    if threshold < POLICY_MIN:
        raise ValueError(f"threshold {threshold}% is below the {POLICY_MIN}% policy minimum")
    return {"applied": threshold}


@trace_agent(agent_name="rag_agent", action_type="act")
def rag_cycle(question: str = QUESTION) -> dict:
    docs = search_kb(question)
    reply = answer(prompt=f"Answer using only the context. Question: {question}", context=docs[:1])
    value = int(re.search(r"(\d+)%", reply["completion"]).group(1))
    return apply_threshold(value)


class StdoutExporter(SpanExporter):
    def export(self, event):
        print(json.dumps(event, default=str))


def main(argv=None) -> int:
    global FAULT
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--fault", choices=["none", "stale_doc", "tool_timeout"], default="none")
    p.add_argument("--runs", type=int, default=1)
    p.add_argument("--backend-only", action="store_true", help="Export to the Django API only")
    p.add_argument("--stdout", action="store_true", help="Print spans as JSON lines; export nowhere else")
    args = p.parse_args(argv)
    FAULT = args.fault

    if args.stdout:
        agentguard.configure(enable_splunk=False, enable_backend=False, exporters=[StdoutExporter()])
    else:
        agentguard.configure(enable_splunk=not args.backend_only, enable_backend=True)

    failures = 0
    for _ in range(args.runs):
        try:
            rag_cycle()
        except Exception as exc:  # the failure is the point of the demo
            failures += 1
            if not args.stdout:
                print(f"rag_agent run failed: {type(exc).__name__}: {exc}")
    client = agentguard.get_client()
    time.sleep(0.5)
    client.stop_worker(timeout=5.0)
    if not args.stdout:
        print(f"rag_agent: {args.runs} run(s), {failures} failed (fault={args.fault})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
