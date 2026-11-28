"""Writer + independent auditor for grounded investigation narratives.

Deterministic scaffold always produces a cited analysis from correlation
evidence. Optional LLM backends can enrich the narrative when configured;
auditor remains a separate pass with stricter grounding checks.
"""
from __future__ import annotations

import json
import os
import re
from typing import Any, Dict, List, Optional

from . import claims as claims_mod


def write_analysis(
    context: Dict[str, Any],
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """Draft root-cause analysis as structured claims + prose rendered from them.

    The scaffold is authoritative. An optional LLM may reword the prose, but the
    auditor checks that prose against the claims, so it can't add facts.
    """
    corr = context.get("correlation") or {}
    tree = context.get("span_tree") or {}
    focus = context.get("focus_agent")
    primary = context.get("primary_trace_id")
    hint = corr.get("verdict_hint") or "UNKNOWN"
    top = corr.get("top_error") or {}
    spans = tree.get("spans") or []
    failed_spans = tree.get("failed_spans") or []

    error_type = top.get("error_type") or _first(failed_spans, "error_type") or ""
    tool_name = top.get("tool_name") or _first(failed_spans, "tool_name") or ""
    if not tool_name and hint == "DEGRADING":
        tool_name = _slowest_tool(spans) or ""

    tool_span = _tool_span(spans, tool_name, failing=hint == "REGRESSION")
    tool_cite = f"span:{tool_span['span_id']}" if tool_span else (f"trace:{primary}" if primary else None)
    agent_cite = f"trace:{primary}" if primary else ("spl:correlation" if corr.get("spl") else None)

    claims: List[Dict[str, Any]] = []
    if focus:
        claims.append({"type": "agent", "value": focus, "cite": agent_cite})

    stale = (context.get("evidence_chain") or {}).get("stale_document")
    if hint == "REGRESSION":
        if error_type:
            claims.append({"type": "error_type", "value": error_type, "cite": tool_cite})
        if tool_name:
            claims.append({"type": "tool", "value": tool_name, "cite": tool_cite})
        claims.append(_count("error_count", corr, "spl:error_rollup"))
        claims.append(_count("failure_rate", corr, "spl:correlation"))
        root = (
            f"Agent '{focus}' shows a server-side regression: "
            f"{corr.get('error_count', 0)} failing tool calls "
            f"({corr.get('failure_rate', 0)}% failure rate)"
            + (f" dominated by {error_type}" if error_type else "")
            + (f" in tool '{tool_name}'" if tool_name else "")
            + "."
        )
        recommendation = (
            (f"Inspect tool '{tool_name}' error handling" if tool_name else "Inspect the failing tool's error handling")
            + (f" for {error_type}" if error_type else "")
            + "; add timeout/retry bounds and validate inputs before the tool call."
        )
        if stale:
            claims.extend(stale_claims(stale))
            root += " " + stale_sentence(stale)
            recommendation = (
                f"Fix retrieval, not the tool: make '{stale['retrieval_name']}' rank {stale['current']} "
                f"above {stale['used']} (re-index, or filter to the latest version of each document)."
            )
    elif hint == "DEGRADING":
        if tool_name:
            claims.append({"type": "tool", "value": tool_name, "cite": tool_cite})
        claims.append(_count("p95_latency", corr, "spl:correlation"))
        claims.append(_count("anomaly_count", corr, "spl:anomaly"))
        root = (
            f"Agent '{focus}' is degrading: p95 latency "
            f"{corr.get('p95_latency')}ms with {corr.get('anomaly_count', 0)} "
            "anomalous buckets and little/no hard errors"
            + (f"; slowest tool '{tool_name}'" if tool_name else "")
            + "."
        )
        recommendation = (
            "Profile the hottest tool spans for N+1 or unbounded work; "
            "cap concurrency and cache repeated lookups."
        )
    else:
        root = (
            f"No clear regression for agent '{focus}' in the investigation window."
            if focus
            else "No clear regression in the investigation window."
        )
        recommendation = "Continue monitoring; no remediation required."

    proposed = _propose_edits(
        context, error_type=error_type or "unknown", tool_name=tool_name, hint=hint
    )

    draft = {
        "status": hint,
        "root_cause": root,
        "recommendation": recommendation,
        "claims": claims,
        "evidence_cites": sorted({c["cite"] for c in claims if c.get("cite")}),
        "evidence": {
            "failure_rate": corr.get("failure_rate"),
            "error_count": corr.get("error_count"),
            "p95_latency": corr.get("p95_latency"),
            "top_error": top,
            "primary_trace_id": primary,
            "span_summary": tree.get("summary"),
        },
        "proposed_edits": proposed,
        "writer": model or os.environ.get("AGENTGUARD_SEER_WRITER", "scaffold"),
    }

    enriched = _maybe_llm_enrich(draft, context, role="writer", model=model)
    if enriched:
        draft["root_cause"] = enriched.get("root_cause") or draft["root_cause"]
        draft["recommendation"] = enriched.get("recommendation") or draft["recommendation"]
        draft["writer"] = enriched.get("model") or draft["writer"]
    return draft


def audit_analysis(
    analysis: Dict[str, Any],
    *,
    evidence: Dict[str, Any],
    model: Optional[str] = None,
) -> Dict[str, Any]:
    """Independent check: every claim must match the evidence it cites, and the
    prose may only mention what the claims establish."""
    corr = evidence.get("correlation") or {}
    hint = corr.get("verdict_hint")
    status = analysis.get("status")
    claims_in = analysis.get("claims") or []
    notes: List[str] = []
    reject_run = False

    idx = claims_mod.EvidenceIndex.from_context(evidence)
    checked = [claims_mod.check_claim(c, idx) for c in claims_in]
    prose = " ".join(
        str(analysis.get(k) or "") for k in ("root_cause", "recommendation")
    )
    prose_issues = claims_mod.check_prose(prose, claims_in, idx)

    if not claims_in:
        notes.append("Analysis has no structured claims.")
    for c in checked:
        if c["result"] != "supported":
            label = c.get("field") or c.get("type")
            notes.append(f"{c['result']} {label}={c.get('value')!r}: {c.get('why')}")
    notes.extend(prose_issues)

    stale = (evidence.get("evidence_chain") or {}).get("stale_document")
    if stale and status == "REGRESSION":
        backed = {
            (c.get("type"), str(c.get("value")))
            for c in checked
            if c["result"] == "supported"
        }
        if ("llm_context", stale["used"]) not in backed or ("retrieved_doc", stale["used"]) not in backed:
            notes.append(
                f"Incomplete: the evidence chain shows the LLM answered from stale {stale['used']} "
                f"(current {stale['current']} ranked #{stale['current_rank']}); the analysis must cite it."
            )

    if hint and status and hint != status and not (
        hint == "UNKNOWN" or status == "UNKNOWN"
    ):
        notes.append(f"Status '{status}' disagrees with correlation hint '{hint}'.")

    if hint == "CLEAR" and status in ("REGRESSION", "DEGRADING"):
        reject_run = True
        notes.append("Cannot page on CLEAR correlation.")

    # Optional second model — can only add rejections, never approve.
    llm = _maybe_llm_enrich(
        {"analysis": analysis, "correlation": corr},
        evidence,
        role="auditor",
        model=model or os.environ.get("AGENTGUARD_SEER_AUDITOR"),
    )
    if llm and llm.get("ok") is False:
        notes.append(llm.get("notes") or "LLM auditor rejected analysis.")

    ok = not notes
    summary = {
        r: sum(1 for c in checked if c["result"] == r)
        for r in ("supported", "contradicted", "unresolved", "uncited")
    }
    return {
        "ok": ok,
        "reject_run": reject_run,
        "notes": "; ".join(notes) if notes else "Grounded.",
        "status": status if ok else hint or status,
        "claims": checked,
        "claim_summary": summary,
        "prose_issues": prose_issues,
        "auditor": model or os.environ.get("AGENTGUARD_SEER_AUDITOR", "scaffold"),
    }


def stale_claims(stale: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Claims for an evidence chain that ends in a stale retrieved document."""
    r_cite, l_cite = f"span:{stale['retrieval_span']}", f"span:{stale['llm_span']}"
    return [
        {"type": "llm_context", "value": stale["used"], "cite": l_cite},
        {"type": "retrieved_doc", "value": stale["used"], "rank": stale["used_rank"], "cite": r_cite},
        {"type": "retrieved_doc", "value": stale["current"], "rank": stale["current_rank"], "cite": r_cite},
        {"type": "tool", "value": stale["retrieval_name"], "cite": r_cite},
    ]


def stale_sentence(stale: Dict[str, Any]) -> str:
    return (
        f"The cause is upstream: the LLM answered from {stale['used']}, which "
        f"'{stale['retrieval_name']}' ranked #{stale['used_rank']} while the current "
        f"{stale['current']} ranked #{stale['current_rank']}."
    )


def _count(fld: str, corr: Dict[str, Any], cite: str) -> Dict[str, Any]:
    return {"type": "count", "field": fld, "value": corr.get(fld), "cite": cite}


def _tool_span(
    spans: List[Dict[str, Any]], tool_name: str, *, failing: bool
) -> Optional[Dict[str, Any]]:
    """Span to cite for a tool claim: the failing (or slowest) call of that tool."""
    cands = [s for s in spans if tool_name and s.get("tool_name") == tool_name and s.get("span_id")]
    if failing:
        bad = [s for s in cands if s.get("status") in ("FAILED", "TIMEOUT")]
        cands = bad or cands
    if not cands:
        return None
    return max(cands, key=lambda s: float(s.get("latency_ms") or 0))


def _propose_edits(
    context: Dict[str, Any],
    *,
    error_type: str,
    tool_name: str,
    hint: str,
) -> List[Dict[str, Any]]:
    """Heuristic structured edits targeting demo agents when paths are known."""
    if hint == "CLEAR":
        return []

    focus = context.get("focus_agent") or "agent"
    # Demo agents live in a single module; prefer that path when present.
    path = "demo/agents/monitors.py"
    if error_type in ("TimeoutError", "TIMEOUT") or hint == "DEGRADING":
        return [
            {
                "path": path,
                "action": "insert_if_missing",
                "marker": "AGENTGUARD_TOOL_TIMEOUT_SEC",
                "text": (
                    f"\n# AgentGuard seer remediation for {focus}/{tool_name or 'tool'}\n"
                    f"AGENTGUARD_TOOL_TIMEOUT_SEC = 30.0  # bound unbounded / tight timeouts\n"
                ),
                "rationale": f"Bound timeouts related to {error_type} on {tool_name or focus}.",
            }
        ]
    if error_type:
        return [
            {
                "path": path,
                "action": "insert_if_missing",
                "marker": "AGENTGUARD_ERROR_GUARD",
                "text": (
                    f"\n# AGENTGUARD_ERROR_GUARD: handle {error_type} from {tool_name or 'tool'}\n"
                    f"def _agentguard_guard_{focus}(exc: Exception) -> None:\n"
                    f"    if type(exc).__name__ == {error_type!r}:\n"
                    f"        raise RuntimeError({error_type!r} + ' guarded') from exc\n"
                    f"    raise\n"
                ),
                "rationale": f"Add explicit guard for {error_type}.",
            }
        ]
    return []


def _slowest_tool(spans: List[Dict[str, Any]]) -> Optional[str]:
    tools = [s for s in spans if s.get("tool_name")]
    if not tools:
        return None
    return str(max(tools, key=lambda s: float(s.get("latency_ms") or 0))["tool_name"])


def _first(rows: List[Dict[str, Any]], key: str) -> Optional[str]:
    for r in rows:
        val = r.get(key)
        if val:
            return str(val)
    return None


def _maybe_llm_enrich(
    draft: Dict[str, Any],
    context: Dict[str, Any],
    *,
    role: str,
    model: Optional[str],
) -> Optional[Dict[str, Any]]:
    """Optional OpenAI-compatible enrichment. Failures return None (scaffold wins)."""
    api_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not api_key or os.environ.get("AGENTGUARD_SEER_LLM", "0") != "1":
        return None
    try:
        from openai import OpenAI

        client = OpenAI(api_key=api_key)
        use_model = model or os.environ.get("AGENTGUARD_SEER_MODEL", "gpt-4o-mini")
        prompt = (
            f"You are the {role} for AgentGuard seer. "
            "Respond with JSON only. Stay grounded in the evidence; do not invent metrics. "
            "Writers: reword root_cause/recommendation only; mention no agent, tool, error "
            "type, trace or number that is not in CLAIMS.\n"
            f"DRAFT/INPUT:\n{json.dumps(draft, default=str)[:6000]}\n"
            f"CONTEXT_KEYS:\n{json.dumps(list(context.keys()))}"
        )
        resp = client.chat.completions.create(
            model=use_model,
            messages=[{"role": "user", "content": prompt}],
            temperature=0,
            response_format={"type": "json_object"},
        )
        text = resp.choices[0].message.content or "{}"
        data = json.loads(text)
        data["model"] = use_model
        return data
    except Exception:
        return None
