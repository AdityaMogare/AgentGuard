"""Evidence chain: walk from the failing span back through the LLM call to the
retrieval that grounded it.

    tool config.apply_threshold FAILED (ValueError)        ← span:t
      ← llm llm.answer used kb/disk-policy@v1              ← span:l
        ← retrieval kb.search returned kb/disk-policy@v1 rank 1,
          kb/disk-policy@v2 rank 4                         ← span:r

``stale_document`` is set when the LLM's context used a document version while
the same retrieval returned a newer version of that document lower down.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

FAILED = ("FAILED", "TIMEOUT")


def parse_ref(ref: str) -> tuple:
    """``kb/disk-policy@v1`` → ("kb/disk-policy", 1); no version → (ref, None)."""
    if "@v" in ref:
        doc, _, ver = ref.rpartition("@v")
        try:
            return doc, int(ver)
        except ValueError:
            return ref, None
    return ref, None


def ref(doc_id: str, version: Any) -> str:
    return f"{doc_id}@v{version}" if version is not None else str(doc_id)


def _attrs(span: Dict[str, Any]) -> Dict[str, Any]:
    a = span.get("attributes")
    return a if isinstance(a, dict) else {}


def _kind(span: Dict[str, Any]) -> str:
    return span.get("span_kind") or ("tool" if span.get("tool_name") else "agent")


def failing_span(spans: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Deepest failing non-agent span (the tool/llm/retrieval call that raised)."""
    failed = [s for s in spans if s.get("status") in FAILED and _kind(s) != "agent"]
    if not failed:
        return None
    return min(failed, key=lambda s: float(s.get("timestamp") or 0))


def build_chain(spans: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    start = failing_span(spans)
    if start is None:
        return None
    before = sorted(
        (
            s for s in spans
            if s.get("parent_span_id") == start.get("parent_span_id")
            and s.get("span_id") != start.get("span_id")
            and float(s.get("timestamp") or 0) <= float(start.get("timestamp") or 0)
        ),
        key=lambda s: float(s.get("timestamp") or 0),
        reverse=True,
    )
    links: List[Dict[str, Any]] = [
        {
            "kind": _kind(start),
            "span_id": start.get("span_id"),
            "name": start.get("tool_name"),
            "status": start.get("status"),
            "error_type": start.get("error_type"),
        }
    ]
    llm = next((s for s in before if _kind(s) == "llm"), None)
    retrieval = next((s for s in before if _kind(s) == "retrieval"), None)
    if llm:
        links.append(
            {
                "kind": "llm",
                "span_id": llm.get("span_id"),
                "name": llm.get("tool_name"),
                "model": _attrs(llm).get("model"),
                "context_doc_ids": list(_attrs(llm).get("context_doc_ids") or []),
            }
        )
    if retrieval:
        docs = _attrs(retrieval).get("documents") or []
        links.append(
            {
                "kind": "retrieval",
                "span_id": retrieval.get("span_id"),
                "name": retrieval.get("tool_name"),
                "query": _attrs(retrieval).get("query"),
                "documents": [
                    {"ref": ref(d.get("doc_id"), d.get("version")), "rank": d.get("rank"), "score": d.get("score")}
                    for d in docs
                ],
            }
        )
    return {"failing_span": start.get("span_id"), "links": links, "stale_document": _stale(llm, retrieval)}


def _stale(llm: Optional[Dict[str, Any]], retrieval: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not llm or not retrieval:
        return None
    docs = _attrs(retrieval).get("documents") or []
    for used in _attrs(llm).get("context_doc_ids") or []:
        doc_id, ver = parse_ref(used)
        if ver is None:
            continue
        used_doc = next((d for d in docs if d.get("doc_id") == doc_id and d.get("version") == ver), None)
        newer = [d for d in docs if d.get("doc_id") == doc_id and (d.get("version") or 0) > ver]
        if used_doc and newer:
            cur = max(newer, key=lambda d: d.get("version") or 0)
            return {
                "used": used,
                "used_rank": used_doc.get("rank"),
                "current": ref(doc_id, cur.get("version")),
                "current_rank": cur.get("rank"),
                "retrieval_span": retrieval.get("span_id"),
                "retrieval_name": retrieval.get("tool_name"),
                "llm_span": llm.get("span_id"),
            }
    return None
