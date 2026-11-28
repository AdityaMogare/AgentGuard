"""Structured claims + the evidence index the auditor checks them against.

A claim is one checkable statement with one citation::

    {"type": "tool",   "value": "psutil.cpu_percent", "cite": "span:ab12…"}
    {"type": "count",  "field": "error_count", "value": 6, "cite": "spl:error_rollup"}

Citations resolve only against evidence the investigation actually collected
(``EvidenceIndex``): spans, traces, and the correlation / error-rollup /
anomaly result sets. A claim is

* ``supported``    — its cite resolves and the cited evidence agrees with it
* ``contradicted`` — its cite resolves but the evidence says otherwise
* ``unresolved``   — its cite points at nothing collected (e.g. a made-up trace)
* ``uncited``      — no cite at all

The prose (root cause + recommendation) is checked too: every agent, tool,
error type, trace ID and counted number it mentions must be backed by a claim,
so a narrative can't smuggle in statements the claims don't make.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Set

ENTITY_FIELDS = {"agent": "agent_name", "tool": "tool_name", "error_type": "error_type"}
# For rollup rows, where values() fields hold lists.
ROLLUP_FIELDS = {"agent": "agent_name", "tool": "tools", "error_type": "error_types"}
NUMERIC_FIELDS = {"error_count", "failure_rate", "p95_latency", "anomaly_count"}
SET_CITES = {
    "spl:correlation": "rollup",
    "spl:error_rollup": "errors",
    "spl:anomaly": "anomalies",
}

ABS_TOL = 0.01
REL_TOL = 0.005

_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
_ERROR_TYPE = re.compile(r"\b([A-Z][A-Za-z0-9]*(?:Error|Exception))s?\b")
_QUOTED = re.compile(r"'([^'\s][^']*)'")
_DOTTED = re.compile(r"\b([a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)+)\b")
_DOC_REF = re.compile(r"(?<![\w/.-])([\w.-]+/[\w./-]+@v\d+)\b")
DOC_TYPES = {"retrieved_doc", "llm_context"}
_COUNTED = re.compile(
    r"(?<![\w.])(\d+(?:\.\d+)?)\s*(%|ms\b|failing\b|failed\b|failures?\b|errors?\b|"
    r"anomalous\b|anomal(?:y|ies)\b|timeouts?\b|[A-Z][A-Za-z0-9]*(?:Error|Exception)s?\b)"
)


def _as_list(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        return [str(v) for v in value if v not in (None, "")]
    return [v.strip() for v in str(value).split(",") if v.strip()]


def _num_eq(a: Any, b: Any) -> bool:
    try:
        x, y = float(a), float(b)
    except (TypeError, ValueError):
        return False
    return abs(x - y) <= max(ABS_TOL, REL_TOL * max(abs(x), abs(y)))


@dataclass
class EvidenceIndex:
    """Everything an investigation collected, indexed for citation lookup."""

    correlation: Dict[str, Any]
    spans: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    traces: Dict[str, List[Dict[str, Any]]] = field(default_factory=dict)
    agents: Set[str] = field(default_factory=set)
    tools: Set[str] = field(default_factory=set)
    error_types: Set[str] = field(default_factory=set)

    @classmethod
    def from_context(cls, context: Dict[str, Any]) -> "EvidenceIndex":
        corr = context.get("correlation") or {}
        idx = cls(correlation=corr)
        span_rows: List[Dict[str, Any]] = []
        span_rows += (context.get("span_tree") or {}).get("spans") or []
        span_rows += (context.get("failure_traces") or {}).get("results") or []
        span_rows += (context.get("slow_traces") or {}).get("results") or []
        for row in span_rows:
            idx._add_row(row)
            if row.get("span_id"):
                idx.spans[str(row["span_id"])] = row
        # Aggregates that carry trace_ids also tie those traces to an agent/tool/error.
        for row in list(corr.get("errors") or []) + list(corr.get("anomalies") or []):
            for tid in _as_list(row.get("trace_ids") or row.get("trace_id")):
                idx._add_row({**row, "trace_id": tid})
        for row in corr.get("rollup") or []:
            idx.agents.update(_as_list(row.get("agent_name")))
            idx.tools.update(_as_list(row.get("tools")))
            idx.error_types.update(_as_list(row.get("error_types")))
        for row in (context.get("failure_rates") or {}).get("agents") or []:
            idx.agents.update(_as_list(row.get("agent_name")))
        if context.get("focus_agent"):
            idx.agents.add(str(context["focus_agent"]))
        return idx

    def _add_row(self, row: Dict[str, Any]) -> None:
        tid = row.get("trace_id")
        if tid:
            self.traces.setdefault(str(tid), []).append(row)
        for key, bucket in (
            ("agent_name", self.agents),
            ("tool_name", self.tools),
            ("error_type", self.error_types),
        ):
            if row.get(key):
                bucket.add(str(row[key]))

    def resolve(self, cite: str) -> Optional[List[Dict[str, Any]]]:
        """Rows a cite points at, or None if it points at nothing collected."""
        if not cite or ":" not in cite:
            return None
        kind, _, ref = cite.partition(":")
        if kind == "span":
            row = self.spans.get(ref)
            return [row] if row else None
        if kind == "trace":
            return self.traces.get(ref) or None
        if cite in SET_CITES:
            spl_key = {"spl:correlation": "spl", "spl:error_rollup": "error_spl"}.get(cite)
            if spl_key and not self.correlation.get(spl_key):
                return None
            if cite == "spl:anomaly" and "anomaly_count" not in self.correlation:
                return None
            return list(self.correlation.get(SET_CITES[cite]) or [])
        return None


def check_claim(claim: Dict[str, Any], idx: EvidenceIndex) -> Dict[str, Any]:
    ctype = claim.get("type")
    cite = claim.get("cite")
    value = claim.get("value")
    out = {**claim}
    if not cite:
        return {**out, "result": "uncited", "why": "no citation"}
    rows = idx.resolve(str(cite))
    if rows is None:
        return {**out, "result": "unresolved", "why": f"{cite} is not in the collected evidence"}

    if ctype == "count":
        fld = claim.get("field")
        if fld not in NUMERIC_FIELDS:
            return {**out, "result": "contradicted", "why": f"unknown numeric field {fld!r}"}
        actual = idx.correlation.get(fld)
        if _num_eq(value, actual):
            return {**out, "result": "supported", "actual": actual}
        return {**out, "result": "contradicted", "actual": actual,
                "why": f"{fld} is {actual}, not {value}"}

    if ctype in DOC_TYPES:
        return _check_doc_claim(claim, rows, out)

    if ctype in ENTITY_FIELDS:
        seen: Set[str] = set()
        for row in rows:
            seen.update(_as_list(row.get(ENTITY_FIELDS[ctype])))
            seen.update(_as_list(row.get(ROLLUP_FIELDS[ctype])))
        if not rows:
            return {**out, "result": "unresolved", "why": f"{cite} returned no rows"}
        if str(value) in seen:
            return {**out, "result": "supported"}
        found = ", ".join(sorted(seen)) or "nothing"
        return {**out, "result": "contradicted", "actual": sorted(seen),
                "why": f"{cite} shows {ENTITY_FIELDS[ctype]}={found}, not {value}"}

    return {**out, "result": "contradicted", "why": f"unknown claim type {ctype!r}"}


def _check_doc_claim(claim: Dict[str, Any], rows: List[Dict[str, Any]], out: Dict[str, Any]) -> Dict[str, Any]:
    """retrieved_doc: the cited retrieval span returned that doc@version (at ``rank``).
    llm_context: the cited llm span had that doc@version in its context."""
    from .chain import parse_ref, ref

    value = str(claim.get("value"))
    span = rows[0] if rows else {}
    attrs = span.get("attributes") if isinstance(span.get("attributes"), dict) else {}
    if claim["type"] == "llm_context":
        ctx = [str(x) for x in attrs.get("context_doc_ids") or []]
        if not ctx and span.get("span_kind") != "llm":
            return {**out, "result": "contradicted", "why": f"{claim['cite']} is not an LLM span"}
        if value in ctx:
            return {**out, "result": "supported"}
        return {**out, "result": "contradicted", "actual": ctx,
                "why": f"{claim['cite']} context was {', '.join(ctx) or 'empty'}, not {value}"}
    docs = attrs.get("documents") or []
    doc_id, ver = parse_ref(value)
    hit = next((d for d in docs if d.get("doc_id") == doc_id and d.get("version") == ver), None)
    returned = ", ".join(f"{ref(d.get('doc_id'), d.get('version'))}#{d.get('rank')}" for d in docs) or "nothing"
    if hit is None:
        return {**out, "result": "contradicted", "why": f"{claim['cite']} returned {returned}, not {value}"}
    if claim.get("rank") is not None and claim["rank"] != hit.get("rank"):
        return {**out, "result": "contradicted", "actual": hit.get("rank"),
                "why": f"{value} was ranked #{hit.get('rank')}, not #{claim['rank']}"}
    return {**out, "result": "supported"}


def check_prose(text: str, claims: Iterable[Dict[str, Any]], idx: EvidenceIndex) -> List[str]:
    """Return issues for prose mentions that no claim backs."""
    claims = list(claims)
    entity_values = {str(c.get("value")) for c in claims if c.get("type") in ENTITY_FIELDS}
    doc_values = {str(c.get("value")) for c in claims if c.get("type") in DOC_TYPES}
    numeric_values = [c.get("value") for c in claims if c.get("type") == "count"]
    cited = {str(c.get("cite") or "").partition(":")[2] for c in claims}
    issues: List[str] = []
    flagged: Set[str] = set()

    def need(entity: str, what: str) -> None:
        if entity not in entity_values and entity not in flagged:
            flagged.add(entity)
            issues.append(f"prose mentions {what} '{entity}' that no claim backs")

    for m in _ERROR_TYPE.finditer(text):
        need(m.group(1), "error type")
    for m in _QUOTED.finditer(text):
        need(m.group(1), "entity")
    for m in _DOTTED.finditer(text):
        if len(m.group(1)) >= 4:
            need(m.group(1), "tool")
    for name in sorted(idx.agents | idx.tools):
        if re.search(rf"(?<![\w.]){re.escape(name)}(?![\w.])", text):
            need(name, "agent/tool")
    for m in _DOC_REF.finditer(text):
        if m.group(1) not in doc_values and m.group(1) not in flagged:
            flagged.add(m.group(1))
            issues.append(f"prose mentions document '{m.group(1)}' that no claim backs")
    for m in _UUID.finditer(text):
        if m.group(0) not in cited:
            issues.append(f"prose mentions trace '{m.group(0)}' that no claim cites")
    for m in _COUNTED.finditer(text):
        num = m.group(1)
        if not any(_num_eq(num, v) for v in numeric_values):
            issues.append(f"prose number '{num} {m.group(2)}' matches no count claim")
    return issues
