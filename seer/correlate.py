"""Deterministic correlation over an exact wall-clock window.

Queries come from the configured TraceStore (``AGENTGUARD_STORE``); on Splunk
they are SPL composed in ``tracestore.splunk`` — the model never writes queries.
Window bounds are epoch seconds so near-instant runs still get a non-zero span.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import tracestore  # noqa: E402
from tracestore.splunk import (  # noqa: E402,F401  (re-exported)
    _epoch_bounds,
    correlation_spl,
    error_rollup_spl,
    window_filter,
)


def classify_verdict(
    *,
    failure_rate: float,
    error_count: int,
    anomaly_count: int,
    p95_latency: float,
    baseline_p95: float = 100.0,
) -> str:
    """Deterministic verdict hint from correlation numbers (not the narrative)."""
    if error_count > 0 and failure_rate >= 5.0:
        return "REGRESSION"
    if anomaly_count > 0 and p95_latency >= baseline_p95 * 1.5:
        return "DEGRADING"
    if anomaly_count > 0:
        return "DEGRADING"
    if failure_rate < 5.0 and error_count == 0:
        return "CLEAR"
    return "UNKNOWN"


def correlate_window(
    *,
    agent_name: Optional[str],
    earliest_epoch: float,
    latest_epoch: float,
) -> Dict[str, Any]:
    earliest_epoch, latest_epoch = _epoch_bounds(earliest_epoch, latest_epoch)
    store = tracestore.get_store()
    win = {"agent": agent_name, "earliest": earliest_epoch, "latest": latest_epoch}
    rollup_res = tracestore.call(store, "correlation_rollup", **win)
    window = {"earliest": earliest_epoch, "latest": latest_epoch}
    if "error" in rollup_res:
        return {
            "error": rollup_res["error"],
            "spl": rollup_res.get("query"),
            "store": rollup_res.get("store"),
            "verdict_hint": "UNKNOWN",
            "window": window,
        }
    err_res = tracestore.call(store, "error_rollup", **win)
    anom_res = tracestore.call(store, "anomalies", **win)
    rollup, errors, anomalies = rollup_res["rows"], err_res["rows"], anom_res["rows"]

    def _f(row: Dict[str, Any], key: str, default: float = 0.0) -> float:
        try:
            return float(row.get(key) or default)
        except (TypeError, ValueError):
            return default

    failure_rate = max((_f(r, "failure_rate") for r in rollup), default=0.0)
    p95 = max((_f(r, "p95_latency") for r in rollup), default=0.0)
    error_count = 0
    for r in errors:
        try:
            error_count += int(float(r.get("error_count") or 0))
        except (TypeError, ValueError):
            error_count += 1

    anomaly_count = len(anomalies)
    hint = classify_verdict(
        failure_rate=failure_rate,
        error_count=error_count,
        anomaly_count=anomaly_count,
        p95_latency=p95,
    )

    top_error = None
    if errors:
        top_error = {
            "error_type": errors[0].get("error_type"),
            "tool_name": errors[0].get("tool_name"),
            "agent_name": errors[0].get("agent_name"),
            "count": errors[0].get("error_count"),
        }

    out = {
        "window": window,
        "store": rollup_res.get("store"),
        "source": rollup_res.get("store"),
        "spl": rollup_res.get("query"),
        "error_spl": err_res.get("query"),
        "anomaly_spl": anom_res.get("query"),
        "anomaly_engine": store.anomaly_engine(),
        "rollup": rollup,
        "errors": errors,
        "anomalies": anomalies,
        "failure_rate": failure_rate,
        "p95_latency": p95,
        "error_count": error_count,
        "anomaly_count": anomaly_count,
        "top_error": top_error,
        "verdict_hint": hint,
        "agent_name": agent_name,
    }
    if "scenario" in rollup_res:
        out["scenario"] = rollup_res["scenario"]
    warnings = [r["error"] for r in (err_res, anom_res) if "error" in r]
    if warnings:
        out["warnings"] = warnings
    return out
