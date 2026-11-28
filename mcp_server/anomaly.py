"""Anomaly detection and failure-rate analysis over the configured TraceStore.

The store (``AGENTGUARD_STORE``: fixture / splunk / postgres) answers; on Splunk
the MLTK DensityFunction is used when installed, otherwise a per-agent baseline
rule (same rule as the fixture and Postgres stores).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import tracestore
from tracestore.splunk import (  # noqa: F401  (re-exported for splunk_app/mltk_setup.py)
    baseline_anomaly_spl,
    failure_rate_spl,
    mltk_density_spl,
)

from . import splunk_client

# Back-compat name: the built-in (non-MLTK) anomaly SPL.
builtin_anomaly_spl = baseline_anomaly_spl


def mock_traces() -> List[Dict[str, Any]]:
    """All spans of the active ground-truth scenario (SPLUNK_MOCK=1)."""
    from tracestore.fixture import load_scenario

    return load_scenario().select()


def anomaly_detection(
    agent_name: Optional[str] = None,
    minutes: int = 60,
) -> Dict[str, Any]:
    store = tracestore.get_store()
    res = tracestore.call(store, "anomalies", agent=agent_name, minutes=minutes)
    out = {
        "engine": store.anomaly_engine(),
        "spl": res.get("query"),
        "store": res.get("store"),
        "source": res.get("store"),
        "anomalies": res["rows"],
        "anomaly_count": len(res["rows"]),
    }
    for k in ("error", "scenario"):
        if k in res:
            out[k] = res[k]
    return out


def failure_rate_analysis(minutes: int = 60) -> Dict[str, Any]:
    store = tracestore.get_store()
    res = tracestore.call(store, "failure_rates", minutes=minutes)
    out = {
        "spl": res.get("query"),
        "store": res.get("store"),
        "source": "error" if "error" in res else res.get("store"),
        "agents": res["rows"],
    }
    for k in ("error", "scenario"):
        if k in res:
            out[k] = res[k]
    return out


def mock_alert_summary() -> List[Dict[str, Any]]:
    return [
        {
            "alert_name": "agentguard_failed_spans",
            "severity": "high",
            "count": "3",
            "latest_agent": "cpu_monitor",
        },
        {
            "alert_name": "agentguard_latency_anomaly",
            "severity": "medium",
            "count": "1",
            "latest_agent": "disk_monitor",
        },
    ]


def alert_summary_spl(hours: int = 24) -> str:
    return (
        f'index=_internal source=*scheduler* ("agentguard_failed" OR "agentguard_latency") '
        f"earliest=-{hours}h "
        "| rex field=_raw \"alert=\"(?<alert_name>[^\\\"]+)\" "
        "| stats count latest(_time) as last_fired by alert_name "
        "| sort -count"
    )


def alert_summary(hours: int = 24) -> Dict[str, Any]:
    if splunk_client.use_mock():
        return {
            "source": "mock",
            "alerts": mock_alert_summary(),
            "spl": alert_summary_spl(hours),
            "note": "Mock alert summary for demo without Splunk alert scheduler",
        }

    spl = alert_summary_spl(hours)
    try:
        rows, source = splunk_client.run_search(spl, count=25)
        return {"source": source, "alerts": rows, "spl": spl}
    except splunk_client.SearchError:
        # Fallback: summarize recent FAILED spans as proxy for fired alerts.
        spl = (
            f"search {splunk_client.trace_base_filter()} status=FAILED earliest=-{hours}h "
            "| stats count latest(_time) as last_seen by agent_name "
            "| eval alert_name=agent_name+\"_failures\", severity=\"high\" "
            "| rename count alert_count "
            "| fields alert_name severity alert_count last_seen agent_name"
        )
        try:
            rows, source = splunk_client.run_search(spl, count=25)
            return {
                "source": source,
                "alerts": rows,
                "spl": spl,
                "note": "Derived from FAILED spans (Splunk alert log unavailable)",
            }
        except splunk_client.SearchError as exc:
            return {"source": "error", "error": str(exc), "alerts": [], "spl": spl}
