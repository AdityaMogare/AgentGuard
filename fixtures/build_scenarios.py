#!/usr/bin/env python3
"""Generate deterministic ground-truth scenarios for SPLUNK_MOCK=1 / eval.

Each scenario is a full span tree (agent span -> tool span per trace) plus an
``expected`` block naming the true root cause. Timestamps are stored as
``t_offset`` seconds relative to "now"; ``mcp_server.fixtures`` anchors them at
load time so wall-clock windows (earliest=-60m) always include them.

Re-generate after editing:  python fixtures/build_scenarios.py
"""
from __future__ import annotations

import json
import random
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

OUT_DIR = Path(__file__).resolve().parent / "scenarios"

# agent_name -> (tool_name, baseline tool latency ms)
AGENTS = {
    "cpu_monitor": ("psutil.cpu_percent", 12.0),
    "memory_monitor": ("psutil.virtual_memory", 18.0),
    "disk_monitor": ("shutil.disk_usage", 25.0),
}
DEFAULT_COUNTS = {"cpu_monitor": 25, "memory_monitor": 24, "disk_monitor": 20}

WINDOW_START = -55 * 60  # oldest trace offset (s)
WINDOW_END = -60  # newest trace offset (s)


def _hex(rng: random.Random, n: int = 16) -> str:
    return "".join(rng.choice("0123456789abcdef") for _ in range(n))


def _trace(
    rng: random.Random,
    *,
    agent: str,
    t_offset: float,
    tool_latency: float,
    status: str = "SUCCESS",
    error_type: Optional[str] = None,
) -> List[Dict[str, Any]]:
    tool, _ = AGENTS[agent]
    trace_id = str(uuid.UUID(int=rng.getrandbits(128), version=4))
    agent_span = _hex(rng)
    tool_span = _hex(rng)
    overhead = round(rng.uniform(0.5, 2.0), 3)
    ok = status == "SUCCESS"
    tool_row = {
        "trace_id": trace_id,
        "span_id": tool_span,
        "parent_span_id": agent_span,
        "agent_name": agent,
        "action_type": "tool",
        "tool_name": tool,
        "status": status,
        "error_type": error_type,
        "latency_ms": round(tool_latency, 3),
        "input": {},
        "output": f"{tool} ok" if ok else "",
        "t_offset": round(t_offset, 3),
    }
    agent_row = {
        "trace_id": trace_id,
        "span_id": agent_span,
        "parent_span_id": None,
        "agent_name": agent,
        "action_type": "observe",
        "tool_name": None,
        "status": status,
        "error_type": error_type,
        "latency_ms": round(tool_latency + overhead, 3),
        "input": {},
        "output": f"{agent} cycle ok" if ok else "",
        "t_offset": round(t_offset + overhead / 1000.0, 3),
    }
    return [agent_row, tool_row]


def _offsets(n: int, shift: float) -> List[float]:
    step = (WINDOW_END - WINDOW_START) / max(1, n - 1)
    return [WINDOW_START + i * step - shift for i in range(n)]


def _healthy_latency(rng: random.Random, base: float) -> float:
    return max(1.0, rng.gauss(base, base * 0.08))


def build(
    name: str,
    description: str,
    seed: int,
    fault: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """fault: {agent, kind: runtime_error|timeout|latency, last_n | since_offset}"""
    rng = random.Random(seed)
    spans: List[Dict[str, Any]] = []
    failing: List[str] = []
    for shift_i, (agent, n) in enumerate(DEFAULT_COUNTS.items()):
        _, base = AGENTS[agent]
        offsets = _offsets(n, shift=shift_i * 7.0)
        for i, off in enumerate(offsets):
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
            rows = _trace(
                rng, agent=agent, t_offset=off, tool_latency=lat, status=status, error_type=err
            )
            spans.extend(rows)
            if hit:
                failing.append(rows[0]["trace_id"])

    if fault is None:
        expected = {
            "verdict": "CLEAR",
            "agent_name": None,
            "error_type": None,
            "tool_name": None,
            "trace_ids": [],
        }
    else:
        err_type = {"runtime_error": "RuntimeError", "timeout": "TimeoutError"}.get(fault["kind"])
        expected = {
            "verdict": "DEGRADING" if fault["kind"] == "latency" else "REGRESSION",
            "agent_name": fault["agent"],
            "error_type": err_type,
            "tool_name": AGENTS[fault["agent"]][0],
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
        "disk_monitor's shutil.disk_usage tool times out (~5s) on the last 5 cycles.",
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
        "healthy",
        "All three agents healthy; an investigation should end CLEAR.",
        404,
        None,
    ),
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
