"""Re-audit an investigation from its ledger alone.

The ledger records the evidence each step collected (correlation numbers, the
primary trace's spans, the evidence chain) and the sealed claims, so anyone
holding the file can re-run the auditor — on the original explanation or on a
different one — without access to Splunk or the database.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from .ledger import verify_ledger
from .verdict import audit_analysis

CHECK_FIELDS = ("result", "why", "actual")


def _last(rows: List[Dict[str, Any]], action: str) -> Dict[str, Any]:
    for r in reversed(rows):
        if r.get("action") == action and r.get("kind") != "refuse" and r.get("ok"):
            return r.get("outputs") or {}
    return {}


def context_from_ledger(rows: List[Dict[str, Any]]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """Rebuild (evidence context, sealed analysis) from ledger rows."""
    detect, loc, corr = _last(rows, "detect"), _last(rows, "localize"), _last(rows, "correlate")
    verdict: Dict[str, Any] = {}
    for r in reversed(rows):
        v = (r.get("outputs") or {}).get("verdict")
        if isinstance(v, dict) and v.get("claims") is not None:
            verdict = v
            break
    context = {
        "focus_agent": loc.get("agent_name") or verdict.get("agent_name"),
        "primary_trace_id": loc.get("primary_trace_id"),
        "trace_ids": loc.get("trace_ids") or [],
        "span_tree": {"spans": loc.get("spans") or []},
        "evidence_chain": loc.get("evidence_chain"),
        "correlation": corr or verdict.get("correlation") or {},
        "failure_rates": detect.get("rates") or {},
    }
    analysis = {
        "status": verdict.get("status"),
        "root_cause": verdict.get("root_cause"),
        "recommendation": verdict.get("recommendation"),
        "claims": [{k: v for k, v in c.items() if k not in CHECK_FIELDS} for c in verdict.get("claims") or []],
    }
    return context, analysis


def reaudit(
    rows: List[Dict[str, Any]],
    *,
    root_cause: Optional[str] = None,
    recommendation: Optional[str] = None,
    status: Optional[str] = None,
) -> Dict[str, Any]:
    ok, errors = verify_ledger(rows)
    context, analysis = context_from_ledger(rows)
    if root_cause is not None:
        analysis["root_cause"] = root_cause
        analysis["recommendation"] = recommendation or ""
    elif recommendation is not None:
        analysis["recommendation"] = recommendation
    if status is not None:
        analysis["status"] = status
    audit = audit_analysis(analysis, evidence=context)
    return {
        "ledger_ok": ok,
        "ledger_errors": errors,
        "run_id": rows[0]["run_id"] if rows else None,
        "analysis": {k: analysis[k] for k in ("status", "root_cause", "recommendation")},
        "audit": audit,
    }
