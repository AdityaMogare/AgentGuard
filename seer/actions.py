"""Internal action adapters — every question goes to the configured TraceStore.

Each result carries ``store`` and ``query`` (SPL for Splunk, an ORM/fixture
description otherwise) so the ledger records exactly where evidence came from.
``spl`` is kept as an alias of ``query`` for older consumers.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tracestore  # noqa: E402
from mcp_server import anomaly  # noqa: E402

FAILED = ("FAILED", "TIMEOUT")


def _result(res: Dict[str, Any]) -> Dict[str, Any]:
    out = {
        "source": "error" if "error" in res else res.get("store"),
        "store": res.get("store"),
        "query": res.get("query"),
        "spl": res.get("query"),
        "results": res["rows"],
    }
    for k in ("error", "scenario"):
        if k in res:
            out[k] = res[k]
    return out


def failure_rates(minutes: int = 60) -> Dict[str, Any]:
    return anomaly.failure_rate_analysis(minutes=minutes)


def search_failures(agent_name: Optional[str] = None, minutes: int = 60) -> Dict[str, Any]:
    return _result(
        tracestore.call(
            tracestore.get_store(), "search",
            agent=agent_name, statuses=FAILED, minutes=minutes, limit=50,
        )
    )


def search_slow(agent_name: Optional[str] = None, minutes: int = 60, limit: int = 20) -> Dict[str, Any]:
    """Slowest spans for an agent — used to localize latency-only regressions."""
    return _result(
        tracestore.call(
            tracestore.get_store(), "slowest", agent=agent_name, minutes=minutes, limit=limit
        )
    )


def explain_failure(trace_id: str) -> Dict[str, Any]:
    res = _result(tracestore.call(tracestore.get_store(), "trace", trace_id=trace_id, limit=50))
    rows: List[Dict[str, Any]] = res.pop("results")
    failed = [r for r in rows if r.get("status") in FAILED]
    return {
        **res,
        "trace_id": trace_id,
        "spans": rows,
        "failed_spans": failed,
        "summary": f"{len(failed)} failed span(s) in trace" if failed else "No failures found in trace",
    }


def run_anomaly(agent_name: Optional[str] = None, minutes: int = 60) -> Dict[str, Any]:
    return anomaly.anomaly_detection(agent_name=agent_name, minutes=minutes)


def dumps(obj: Any) -> str:
    return json.dumps(obj, indent=2, default=str)
