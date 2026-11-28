#!/usr/bin/env python3
"""Generate deterministic ground-truth scenarios for the fixture store / eval.

Each scenario is a full span tree plus an ``expected`` block naming the true
root cause. Span shapes match what the SDK emits for the demo agents
(``demo/agents/monitors.py``, ``demo/agents/rag_agent.py``): ``span_kind``,
``attributes`` and ``code_function``/``code_filepath`` included.

Timestamps are ``t_offset`` seconds relative to "now"; ``tracestore.fixture``
anchors them at load time so wall-clock windows always include them.

Re-generate after editing:  python fixtures/build_scenarios.py
"""
from __future__ import annotations

import json
import random
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

OUT_DIR = Path(__file__).resolve().parent / "scenarios"
MONITORS = "demo/agents/monitors.py"
RAG = "demo/agents/rag_agent.py"

# agent_name -> (tool_name, baseline tool latency ms, tool fn, agent fn)
AGENTS = {
    "cpu_monitor": ("psutil.cpu_percent", 12.0, "read_cpu", "cpu_monitor_cycle"),
    "memory_monitor": ("psutil.virtual_memory", 18.0, "read_memory", "memory_monitor_cycle"),
    "disk_monitor": ("psutil.disk_usage", 25.0, "read_disk", "disk_monitor_cycle"),
}
DEFAULT_COUNTS = {"cpu_monitor": 25, "memory_monitor": 24, "disk_monitor": 20}
RAG_RUNS = 20

WINDOW_START = -55 * 60  # oldest trace offset (s)
WINDOW_END = -60  # newest trace offset (s)

# Mirrors demo/agents/rag_agent.py
KB = {
    ("kb/disk-policy", 2): ("policies/disk.md", "Disk usage alert threshold is 90%. Values below the 85% minimum are rejected."),
    ("kb/disk-policy", 1): ("policies/archive/disk-2023.md", "Disk usage alert threshold is 80%."),
    ("kb/alerts", 3): ("runbooks/alerts.md", "Alerts page the on-call engineer when a threshold is crossed."),
    ("kb/cpu-policy", 2): ("policies/cpu.md", "CPU usage alert threshold is 85%."),
}
RAG_SCORES = {
    "none": [(("kb/disk-policy", 2), 0.88), (("kb/disk-policy", 1), 0.52), (("kb/alerts", 3), 0.47), (("kb/cpu-policy", 2), 0.41)],
    "stale_doc": [(("kb/disk-policy", 1), 0.82), (("kb/alerts", 3), 0.61), (("kb/cpu-policy", 2), 0.55), (("kb/disk-policy", 2), 0.41)],
}
QUESTION = "What is the disk usage alert threshold?"


def _uuid(rng: random.Random) -> str:
    return str(uuid.UUID(int=rng.getrandbits(128), version=4))


def _span(rng, trace_id, parent, agent, *, kind, tool, status, err, latency, t, fn, path, attributes=None, output="", action=None):
    return {
        "trace_id": trace_id,
        "span_id": _uuid(rng),
        "parent_span_id": parent,
        "agent_name": agent,
        "action_type": action or {"agent": "observe", "tool": "tool", "retrieval": "retrieve", "llm": "generate"}[kind],
        "span_kind": kind,
        "tool_name": tool,
        "status": status,
        "error_type": err,
        "latency_ms": round(latency, 3),
        "input": {},
        "output": output,
        "attributes": attributes or {},
        "code_function": fn,
        "code_filepath": path,
        "t_offset": round(t, 3),
    }


def _monitor_trace(rng, *, agent, t_offset, tool_latency, status="SUCCESS", error_type=None):
    tool, _, tool_fn, agent_fn = AGENTS[agent]
    trace_id = _uuid(rng)
    agent_id = _uuid(rng)
    overhead = round(rng.uniform(0.5, 2.0), 3)
    ok = status == "SUCCESS"
    tool_row = _span(
        rng, trace_id, agent_id, agent, kind="tool", tool=tool, status=status, err=error_type,
        latency=tool_latency, t=t_offset, fn=f"demo.agents.monitors:{tool_fn}", path=MONITORS,
        output=f"{tool} ok" if ok else "",
    )
    agent_row = _span(
        rng, trace_id, None, agent, kind="agent", tool=None, status=status, err=error_type,
        latency=tool_latency + overhead, t=t_offset + overhead / 1000.0,
        fn=f"demo.agents.monitors:{agent_fn}", path=MONITORS, output=f"{agent} cycle ok" if ok else "",
    )
    agent_row["span_id"] = agent_id
    return [agent_row, tool_row]


def _rag_trace(rng, *, t_offset, fault):
    """agent → retrieval → llm → tool, as demo/agents/rag_agent.py emits."""
    trace_id = _uuid(rng)
    agent_id = _uuid(rng)
    ranked = RAG_SCORES[fault]
    docs = [
        {"doc_id": d, "version": v, "score": score, "rank": i + 1, "source": KB[(d, v)][0], "snippet": KB[(d, v)][1]}
        for i, ((d, v), score) in enumerate(ranked)
    ]
    top = docs[0]
    value = "80" if top["version"] == 1 else "90"
    r_lat, l_lat, t_lat = rng.uniform(30, 45), rng.uniform(180, 260), rng.uniform(8, 14)
    failed = fault == "stale_doc"
    status, err = ("FAILED", "ValueError") if failed else ("SUCCESS", None)
    t = t_offset
    retrieval = _span(
        rng, trace_id, agent_id, "rag_agent", kind="retrieval", tool="kb.search", status="SUCCESS", err=None,
        latency=r_lat, t=t, fn="demo.agents.rag_agent:search_kb", path=RAG,
        attributes={"query": QUESTION, "top_k": 4, "documents": docs}, output="4 documents",
    )
    t += l_lat / 1000.0
    completion = f"The disk usage alert threshold is {value}%."
    llm = _span(
        rng, trace_id, agent_id, "rag_agent", kind="llm", tool="llm.answer", status="SUCCESS", err=None,
        latency=l_lat, t=t, fn="demo.agents.rag_agent:answer", path=RAG,
        attributes={
            "model": "stub-extractor",
            "prompt": f"Answer using only the context. Question: {QUESTION}",
            "completion": completion,
            "finish_reason": "stop",
            "context_doc_ids": [f"{top['doc_id']}@v{top['version']}"],
        },
        output=completion,
    )
    t += t_lat / 1000.0
    tool = _span(
        rng, trace_id, agent_id, "rag_agent", kind="tool", tool="config.apply_threshold", status=status, err=err,
        latency=t_lat, t=t, fn="demo.agents.rag_agent:apply_threshold", path=RAG,
        output="" if failed else f"{{'applied': {value}}}",
    )
    agent = _span(
        rng, trace_id, None, "rag_agent", kind="agent", tool=None, status=status, err=err,
        latency=r_lat + l_lat + t_lat + 1.0, t=t + 0.001, fn="demo.agents.rag_agent:rag_cycle", path=RAG, action="act",
    )
    agent["span_id"] = agent_id
    return [agent, retrieval, llm, tool], failed


def _offsets(n: int, shift: float) -> List[float]:
    step = (WINDOW_END - WINDOW_START) / max(1, n - 1)
    return [WINDOW_START + i * step - shift for i in range(n)]


def _healthy_latency(rng: random.Random, base: float) -> float:
    return max(1.0, rng.gauss(base, base * 0.08))


def build(name: str, description: str, seed: int, fault: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """fault: {agent, kind: runtime_error|timeout|latency|stale_doc, last_n | since_offset}"""
    rng = random.Random(seed)
    spans: List[Dict[str, Any]] = []
    failing: List[str] = []
    for shift_i, (agent, n) in enumerate(DEFAULT_COUNTS.items()):
        _, base, _, _ = AGENTS[agent]
        for i, off in enumerate(_offsets(n, shift=shift_i * 7.0)):
            status, err, lat = "SUCCESS", None, _healthy_latency(rng, base)
            hit = False
            if fault and fault["agent"] == agent:
                if fault["kind"] in ("runtime_error", "timeout"):
                    hit = i >= n - fault["last_n"]
                elif fault["kind"] == "latency":
                    hit = off >= fault["since_offset"]
            if hit and fault["kind"] == "runtime_error":
                status, err, lat = "FAILED", "RuntimeError", base * 0.5
            elif hit and fault["kind"] == "timeout":
                status, err, lat = "TIMEOUT", "TimeoutError", rng.uniform(4900, 5100)
            elif hit and fault["kind"] == "latency":
                lat = rng.gauss(base * 4.5, base * 0.3)
            rows = _monitor_trace(rng, agent=agent, t_offset=off, tool_latency=lat, status=status, error_type=err)
            spans.extend(rows)
            if hit:
                failing.append(rows[0]["trace_id"])

    if fault and fault["kind"] == "stale_doc":
        for i, off in enumerate(_offsets(RAG_RUNS, shift=21.0)):
            mode = "stale_doc" if i >= RAG_RUNS - fault["last_n"] else "none"
            rows, failed = _rag_trace(rng, t_offset=off, fault=mode)
            spans.extend(rows)
            if failed:
                failing.append(rows[0]["trace_id"])

    if fault is None:
        expected: Dict[str, Any] = {"verdict": "CLEAR", "agent_name": None, "error_type": None, "tool_name": None, "trace_ids": []}
    elif fault["kind"] == "stale_doc":
        expected = {
            "verdict": "REGRESSION",
            "agent_name": "rag_agent",
            "error_type": "ValueError",
            "tool_name": "config.apply_threshold",
            "root_document": "kb/disk-policy@v1",
            "current_document": "kb/disk-policy@v2",
            "code_function": "demo.agents.rag_agent:search_kb",
            "trace_ids": failing,
        }
    else:
        err_type = {"runtime_error": "RuntimeError", "timeout": "TimeoutError"}.get(fault["kind"])
        tool, _, tool_fn, _ = AGENTS[fault["agent"]]
        expected = {
            "verdict": "DEGRADING" if fault["kind"] == "latency" else "REGRESSION",
            "agent_name": fault["agent"],
            "error_type": err_type,
            "tool_name": tool,
            "code_function": f"demo.agents.monitors:{tool_fn}",
            "trace_ids": failing,
        }
    spans.sort(key=lambda r: r["t_offset"])
    return {"name": name, "description": description, "expected": expected, "spans": spans}


SCENARIOS = [
    (
        "tool_runtime_error",
        "cpu_monitor's psutil.cpu_percent tool raises RuntimeError on the last 6 cycles "
        "(matches demo/inject_failure.py).",
        101,
        {"agent": "cpu_monitor", "kind": "runtime_error", "last_n": 6},
    ),
    (
        "tool_timeout",
        "disk_monitor's psutil.disk_usage tool times out (~5s) on the last 5 cycles.",
        202,
        {"agent": "disk_monitor", "kind": "timeout", "last_n": 5},
    ),
    (
        "latency_degradation",
        "memory_monitor's psutil.virtual_memory tool gets ~4.5x slower in the last 15 "
        "minutes; no hard errors.",
        303,
        {"agent": "memory_monitor", "kind": "latency", "since_offset": -15 * 60},
    ),
    (
        "rag_stale_doc",
        "rag_agent's kb.search ranks the archived kb/disk-policy@v1 (80%) above the current "
        "v2 (90%, ranked 4th) on the last 6 runs; the LLM answers 80% from it and "
        "config.apply_threshold rejects it (ValueError). The tool is where it fails, not why.",
        505,
        {"agent": "rag_agent", "kind": "stale_doc", "last_n": 6},
    ),
    ("healthy", "All agents healthy; an investigation should end CLEAR.", 404, None),
]


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, desc, seed, fault in SCENARIOS:
        data = build(name, desc, seed, fault)
        path = OUT_DIR / f"{name}.json"
        path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")
        print(f"wrote {path.relative_to(OUT_DIR.parent.parent)} ({len(data['spans'])} spans)")


if __name__ == "__main__":
    main()
