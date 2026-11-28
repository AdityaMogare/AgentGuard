"""Targeted remediation proposals.

The target is the function that actually failed, taken from the span's
``code_function`` / ``code_filepath`` (recorded by the SDK) — or, when the
evidence chain ends in a stale document, the retrieval function. Each proposal
is a pair of structured edits for ``seer.remediate``: a self-contained helper
added after the module's imports, and a decorator on the target function
(inserted directly above ``def``, i.e. innermost, so tracing still records the
outcome).

Error kinds and fixes:
  stale document          → keep only the latest version of each document, at its best rank
  TimeoutError            → bounded retry on TimeoutError
  RuntimeError/OSError/…  → bounded retry on that error (treated as transient)
  ValueError/TypeError/…  → no code edit: the tool rejected bad input correctly;
                            the cause is the caller (see the evidence chain)
  DEGRADING (latency)     → time-budget warning on the slowest tool
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

TRANSIENT = {"RuntimeError", "OSError", "ConnectionError", "IOError", "TimeoutError"}
VALIDATION = {"ValueError", "TypeError", "KeyError", "AssertionError"}

HELPERS = {
    "_agentguard_retry": '''

def _agentguard_retry(*exc_types, attempts=3, backoff_s=0.2):
    """AgentGuard seer remediation: retry transient failures a bounded number of times."""
    import functools
    import time as _time

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            for attempt in range(1, attempts + 1):
                try:
                    return fn(*args, **kwargs)
                except exc_types:
                    if attempt == attempts:
                        raise
                    _time.sleep(backoff_s * attempt)
        return wrapper
    return decorator
''',
    "_agentguard_latest_versions": '''

def _agentguard_latest_versions(fn):
    """AgentGuard seer remediation: keep only the newest version of each document,
    placed at the best rank any of its versions achieved."""
    import functools

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        docs = list(fn(*args, **kwargs) or [])
        best_rank, latest = {}, {}
        for rank, doc in enumerate(docs):
            key = doc.get("doc_id") or doc.get("id")
            best_rank.setdefault(key, rank)
            if key not in latest or (doc.get("version") or 0) > (latest[key].get("version") or 0):
                latest[key] = doc
        return [latest[k] for k in sorted(latest, key=best_rank.get)]
    return wrapper
''',
    "_agentguard_time_budget": '''

def _agentguard_time_budget(ms):
    """AgentGuard seer remediation: log a warning when a call exceeds its latency budget."""
    import functools
    import logging
    import time as _time

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            start = _time.perf_counter()
            try:
                return fn(*args, **kwargs)
            finally:
                took = (_time.perf_counter() - start) * 1000.0
                if took > ms:
                    logging.getLogger("agentguard").warning(
                        "%s took %.1fms (budget %.1fms)", fn.__qualname__, took, ms
                    )
        return wrapper
    return decorator
''',
}


def _target(span: Optional[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    if not span:
        return None
    fn, path = span.get("code_function"), span.get("code_filepath")
    if not fn or not path or ":" not in fn:
        return None
    return {"function": fn.split(":", 1)[1], "code_function": fn, "path": path, "span_id": span.get("span_id")}


def _span_by_id(spans: List[Dict[str, Any]], span_id: Optional[str]) -> Optional[Dict[str, Any]]:
    return next((s for s in spans if s.get("span_id") == span_id), None) if span_id else None


def _edits(target: Dict[str, str], helper: str, decorator: str, rationale: str) -> List[Dict[str, Any]]:
    return [
        {
            "path": target["path"],
            "action": "add_helper",
            "marker": f"def {helper}(",
            "text": HELPERS[helper],
            "rationale": rationale,
            "target": target["code_function"],
        },
        {
            "path": target["path"],
            "action": "decorate_function",
            "function": target["function"],
            "decorator": decorator,
            "rationale": rationale,
            "target": target["code_function"],
        },
    ]


def propose(context: Dict[str, Any], *, hint: str, error_type: str, tool_name: str) -> Dict[str, Any]:
    """Return ``{"edits": [...], "target": code_function | None, "note": str}``."""
    if hint not in ("REGRESSION", "DEGRADING"):
        return {"edits": [], "target": None, "note": "No regression — nothing to fix."}

    spans = (context.get("span_tree") or {}).get("spans") or []
    chain = context.get("evidence_chain") or {}
    stale = chain.get("stale_document")

    if stale:
        target = _target(_span_by_id(spans, stale.get("retrieval_span")))
        if target:
            why = (
                f"{target['code_function']} returned stale {stale['used']} above {stale['current']}; "
                "serve only the latest version of each document."
            )
            return {"edits": _edits(target, "_agentguard_latest_versions", "@_agentguard_latest_versions", why),
                    "target": target["code_function"], "note": why}

    if hint == "DEGRADING":
        tools = [s for s in spans if s.get("tool_name") == tool_name] or [s for s in spans if s.get("tool_name")]
        slow = max(tools, key=lambda s: float(s.get("latency_ms") or 0)) if tools else None
        target = _target(slow)
        if target:
            anomalies = (context.get("correlation") or {}).get("anomalies") or []
            try:
                baseline = float(anomalies[0].get("baseline_latency"))
            except (IndexError, TypeError, ValueError):
                baseline = float(slow.get("latency_ms") or 100) / 2
            budget = round(max(1.0, baseline * 2), 1)
            why = f"{target['code_function']} exceeds 2x its latency baseline; flag calls over {budget}ms."
            return {"edits": _edits(target, "_agentguard_time_budget", f"@_agentguard_time_budget(ms={budget})", why),
                    "target": target["code_function"], "note": why}
        return {"edits": [], "target": None, "note": "Slow tool has no code location recorded."}

    failing = _span_by_id(spans, chain.get("failing_span")) or next(
        (s for s in spans if s.get("tool_name") == tool_name and s.get("status") in ("FAILED", "TIMEOUT")), None
    )
    target = _target(failing)
    if not target:
        return {"edits": [], "target": None, "note": "Failing span has no code location recorded (upgrade the SDK)."}
    if error_type in VALIDATION:
        return {
            "edits": [],
            "target": target["code_function"],
            "note": f"{target['code_function']} raised {error_type} on bad input — the tool is right to reject it; "
                    "fix whatever produced the input.",
        }
    if error_type in TRANSIENT:
        why = f"{target['code_function']} raised {error_type}; retry it a bounded number of times."
        return {"edits": _edits(target, "_agentguard_retry", f"@_agentguard_retry({error_type}, attempts=3)", why),
                "target": target["code_function"], "note": why}
    return {"edits": [], "target": target["code_function"],
            "note": f"No automatic fix for {error_type} in {target['code_function']}."}
