#!/usr/bin/env python3
"""
AgentGuard MCP server — query agent telemetry from any TraceStore.

Environment:
  AGENTGUARD_STORE           fixture | splunk | postgres  (default: fixture when
                             SPLUNK_MOCK=1, splunk when SPLUNK_MOCK=0)
  AGENTGUARD_SCENARIO        ground-truth scenario for the fixture store
  SPLUNK_HOST                https://localhost:8089
  SPLUNK_REST_TOKEN          Splunk session key (Splunk auth scheme)
  SPLUNK_TOKEN               Alias for SPLUNK_REST_TOKEN
  SPLUNK_AI_ASSISTANT_ENABLED=1  Enable NL→SPL via AI Assistant API
  DATABASE_URL               Backend database for AGENTGUARD_STORE=postgres
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from mcp.server.fastmcp import FastMCP
except ImportError:
    FastMCP = None  # type: ignore

import tracestore  # noqa: E402
from mcp_server import ai_assistant, anomaly  # noqa: E402

mcp = FastMCP("agentguard") if FastMCP else None

FAILED = ("FAILED", "TIMEOUT")


def _payload(res: Dict[str, Any], **extra: Any) -> Dict[str, Any]:
    out = {
        "store": res.get("store"),
        "source": res.get("store"),
        "spl": res.get("query"),
        **extra,
    }
    for k in ("error", "scenario"):
        if k in res:
            out[k] = res[k]
    return out


def search_agent_traces(
    agent_name: Optional[str] = None,
    status: Optional[str] = None,
    minutes: int = 15,
) -> str:
    """Search recent agent spans. Filter by agent_name and status (SUCCESS/FAILED/TIMEOUT)."""
    res = tracestore.call(
        tracestore.get_store(),
        "search",
        agent=agent_name,
        statuses=[status] if status else None,
        minutes=minutes,
        limit=50,
    )
    return json.dumps(_payload(res, results=res["rows"]), indent=2, default=str)


def explain_agent_failure(trace_id: str) -> str:
    """Return span details and error context for a failed agent trace_id."""
    res = tracestore.call(tracestore.get_store(), "trace", trace_id=trace_id, limit=20)
    rows = res["rows"]
    failed = [r for r in rows if r.get("status") in FAILED]
    return json.dumps(
        _payload(
            res,
            trace_id=trace_id,
            spans=rows,
            failed_spans=failed,
            summary=f"{len(failed)} failed span(s) in trace" if failed else "No failures found in trace",
        ),
        indent=2,
        default=str,
    )


def agent_health_summary(minutes: int = 60) -> str:
    """Aggregate pass/fail rates and top error types by agent_name."""
    res = tracestore.call(tracestore.get_store(), "health", minutes=minutes)
    return json.dumps(_payload(res, agents=res["rows"]), indent=2, default=str)


if mcp:
    for _tool in (search_agent_traces, explain_agent_failure, agent_health_summary):
        mcp.tool()(_tool)

    @mcp.tool()
    def nl_search(question: str) -> str:
        """Convert natural language to SPL and run the search. Falls back to rule-based SPL if AI Assistant is unavailable."""
        return json.dumps(ai_assistant.nl_search(question), indent=2)

    @mcp.tool()
    def anomaly_detection(agent_name: Optional[str] = None, minutes: int = 60) -> str:
        """Detect latency/event anomalies using MLTK DensityFunction (Splunk) or the per-agent latency baseline rule."""
        return json.dumps(anomaly.anomaly_detection(agent_name, minutes), indent=2)

    @mcp.tool()
    def failure_rate_analysis(minutes: int = 60) -> str:
        """Compute failure rates and error types per agent over a time window."""
        return json.dumps(anomaly.failure_rate_analysis(minutes), indent=2)

    @mcp.tool()
    def alert_summary(hours: int = 24) -> str:
        """Summarize fired AgentGuard Splunk alerts (or FAILED-span proxy when alert log unavailable)."""
        return json.dumps(anomaly.alert_summary(hours), indent=2)

    @mcp.tool()
    def check_ai_features() -> str:
        """Report availability of Splunk AI Assistant, MLTK, and fallback modes."""
        return json.dumps(ai_assistant.check_ai_features(), indent=2)


def main():
    if mcp is None:
        print("Install MCP: pip install \"mcp<2\"")
        raise SystemExit(1)
    mcp.run()


if __name__ == "__main__":
    main()
