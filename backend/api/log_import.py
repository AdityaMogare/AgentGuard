"""Convert someone else's agent logs into AgentGuard span events.

Input is a list of flat-ish records (JSON lines, a JSON array, or CSV rows).
Each record is one step an agent took. ``convert()`` maps their field names
onto ours, fills in what can be derived, and returns events ``upsert_span``
accepts:

* IDs that aren't UUIDs (``"run-42"``, ``"abc123"``) become stable UUIDs, so
  parent links keep working.
* Timestamps in ISO 8601 or epoch seconds/ms/µs/ns become epoch seconds.
* Status words (``ok``, ``error``, ``timeout``, HTTP codes, booleans) become
  ``SUCCESS`` / ``FAILED`` / ``TIMEOUT``.
* A trace with no ``agent`` span gets one, so every run has a root whose
  status reflects its steps.

Only ``trace_id`` is strictly required per record; ``agent_name`` can come
from a default. Records that can't be converted are reported, not guessed.
"""
from __future__ import annotations

import csv
import io
import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Optional

# Our field -> names commonly used for it elsewhere (checked after an explicit mapping).
ALIASES: Dict[str, List[str]] = {
    "trace_id": ["trace_id", "traceId", "trace", "run_id", "runId", "session_id", "conversation_id"],
    "span_id": ["span_id", "spanId", "id", "step_id", "event_id"],
    "parent_span_id": ["parent_span_id", "parentSpanId", "parent_id", "parentId", "parent"],
    "agent_name": ["agent_name", "agentName", "agent", "service", "service_name", "app"],
    "span_kind": ["span_kind", "kind", "type", "step_type", "run_type"],
    "tool_name": ["tool_name", "toolName", "tool", "name", "operation", "function"],
    "status": ["status", "state", "outcome", "success", "status_code", "level"],
    "error_type": ["error_type", "errorType", "exception_type", "error.type", "exception", "error"],
    "latency_ms": ["latency_ms", "duration_ms", "durationMs", "elapsed_ms", "latency"],
    "timestamp": ["timestamp", "time", "ts", "start_time", "startTime", "created_at", "@timestamp"],
    "attributes": ["attributes", "metadata", "extra"],
    "input": ["input", "inputs", "args", "request"],
    "output": ["output", "outputs", "result_text", "response"],
}

KINDS = {"agent", "tool", "retrieval", "llm"}
KIND_WORDS = {
    "chain": "agent", "agent": "agent", "workflow": "agent", "run": "agent",
    "tool": "tool", "function": "tool", "action": "tool",
    "retriever": "retrieval", "retrieval": "retrieval", "search": "retrieval",
    "llm": "llm", "chat": "llm", "generation": "llm", "completion": "llm", "model": "llm",
}
OK_WORDS = {"success", "succeeded", "ok", "pass", "passed", "true", "completed", "done", "info", "unset"}
FAIL_WORDS = {"failed", "failure", "fail", "error", "errored", "exception", "false", "critical", "fatal"}
TIMEOUT_WORDS = {"timeout", "timed_out", "timedout", "deadline_exceeded"}

# Fixed namespace so the same source ID always maps to the same UUID.
_NS = uuid.UUID("6f1c3b2e-9d7a-4c55-8a3e-a9e7b1c2d3f4")


@dataclass
class ImportResult:
    events: List[Dict[str, Any]] = field(default_factory=list)
    skipped: List[str] = field(default_factory=list)  # one reason per skipped record
    synthesized_roots: int = 0


def read_records(text: str, fmt: str = "auto") -> List[Dict[str, Any]]:
    """Parse JSON lines, a JSON array (or {"spans"|"data"|"events"|"records": [...]}), or CSV."""
    stripped = text.lstrip()
    if fmt == "auto":
        if stripped.startswith("["):
            fmt = "json"
        elif stripped.startswith("{"):
            try:
                json.loads(text)
                fmt = "json"  # one object, possibly wrapping a list
            except ValueError:
                fmt = "jsonl"
        else:
            fmt = "csv"
    if fmt == "json":
        data = json.loads(text)
        if isinstance(data, dict):
            data = _wrapped(data) or [data]
        return [r for r in data if isinstance(r, dict)]
    if fmt == "jsonl":
        out = []
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("{"):
                out.append(json.loads(line))
        return out
    if fmt == "csv":
        return [dict(r) for r in csv.DictReader(io.StringIO(text))]
    raise ValueError(f"unknown format {fmt!r} (use auto, jsonl, json or csv)")


def _wrapped(d: Dict[str, Any]) -> Optional[List[Any]]:
    for key in ("spans", "data", "events", "records", "items"):
        if isinstance(d.get(key), list):
            return d[key]
    return None


def convert(
    records: Iterable[Dict[str, Any]],
    mapping: Optional[Dict[str, str]] = None,
    default_agent: Optional[str] = None,
    shift_to: Optional[float] = None,
) -> ImportResult:
    """Map records to span events. ``mapping`` is ours -> theirs (dotted paths allowed).
    ``shift_to`` moves every timestamp so the newest lands at that epoch time."""
    mapping = mapping or {}
    unknown = set(mapping) - set(ALIASES)
    if unknown:
        raise ValueError(f"unknown target field(s) {sorted(unknown)}; choose from {sorted(ALIASES)}")
    res = ImportResult()
    for n, rec in enumerate(records, 1):
        try:
            res.events.append(_convert_one(rec, mapping, default_agent, n))
        except ValueError as exc:
            res.skipped.append(f"record {n}: {exc}")
    res.synthesized_roots = _add_roots(res.events)
    if shift_to is not None:
        stamps = [e["timestamp"] for e in res.events if e.get("timestamp") is not None]
        if stamps:
            delta = shift_to - max(stamps)
            for e in res.events:
                if e.get("timestamp") is not None:
                    e["timestamp"] += delta
    return res


def _get(rec: Dict[str, Any], ours: str, mapping: Dict[str, str]) -> Any:
    names = [mapping[ours]] if ours in mapping else ALIASES[ours]
    for name in names:
        val = _path(rec, name)
        if val not in (None, ""):
            return val
    return None


def _path(rec: Dict[str, Any], name: str) -> Any:
    if name in rec:
        return rec[name]
    cur: Any = rec
    for part in name.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _convert_one(rec: Dict[str, Any], mapping: Dict[str, str], default_agent: Optional[str], n: int) -> Dict[str, Any]:
    raw_trace = _get(rec, "trace_id", mapping)
    if raw_trace is None:
        raise ValueError("no trace/run id (map one with --map trace_id=<field>)")
    agent = _get(rec, "agent_name", mapping) or default_agent
    if not agent:
        raise ValueError("no agent name (map one with --map agent_name=<field> or pass --agent-name)")
    trace_id = as_uuid(raw_trace, "trace")
    raw_span = _get(rec, "span_id", mapping)
    span_id = as_uuid(raw_span, "span") if raw_span is not None else as_uuid(f"{raw_trace}#{n}", "span")
    raw_parent = _get(rec, "parent_span_id", mapping)

    error_raw = _get(rec, "error_type", mapping)
    error_type = _error_type(error_raw)
    status = normalize_status(_get(rec, "status", mapping), has_error=error_type is not None)
    message = None
    if error_type and " " in error_type:  # a message, not a type name
        message, error_type = error_type, None
    if status == "TIMEOUT" and not error_type:
        error_type = "TimeoutError"
    if status != "SUCCESS" and not error_type:
        error_type = "Error"
    if status == "SUCCESS":
        error_type = message = None

    tool = _get(rec, "tool_name", mapping)
    kind = normalize_kind(_get(rec, "span_kind", mapping), has_tool=tool is not None)
    attrs = _get(rec, "attributes", mapping)
    latency = _get(rec, "latency_ms", mapping)
    inp = _get(rec, "input", mapping)
    out = _get(rec, "output", mapping)
    if out is None and message:
        out = message

    event: Dict[str, Any] = {
        "trace_id": str(trace_id),
        "span_id": str(span_id),
        "parent_span_id": str(as_uuid(raw_parent, "span")) if raw_parent is not None else None,
        "agent_name": str(agent),
        "span_kind": kind,
        "action_type": kind if kind != "agent" else "act",
        "tool_name": str(tool) if tool is not None and kind != "agent" else None,
        "status": status,
        "error_type": error_type,
        "latency_ms": _float(latency, "latency_ms"),
        "timestamp": parse_timestamp(_get(rec, "timestamp", mapping)),
        "attributes": attrs if isinstance(attrs, dict) else {},
        "input": inp if isinstance(inp, dict) else ({"value": inp} if inp is not None else {}),
        "output": out if isinstance(out, str) else (json.dumps(out, default=str) if out is not None else ""),
    }
    return event


def as_uuid(value: Any, kind: str) -> uuid.UUID:
    """A real UUID is kept; anything else maps to the same UUID every time."""
    s = str(value).strip()
    try:
        return uuid.UUID(s)
    except ValueError:
        return uuid.uuid5(_NS, f"{kind}:{s}")


def normalize_status(value: Any, has_error: bool = False) -> str:
    if value is None or value == "":
        return "FAILED" if has_error else "SUCCESS"
    if isinstance(value, bool):
        return "SUCCESS" if value else "FAILED"
    if isinstance(value, (int, float)) or str(value).strip().isdigit():
        code = int(float(value))
        if code in (0, 1) and not has_error:  # OTel: 0 unset, 1 ok, 2 error
            return "SUCCESS"
        if code == 2 or code >= 400:
            return "TIMEOUT" if code in (408, 504) else "FAILED"
        return "FAILED" if has_error else "SUCCESS"
    word = str(value).strip().lower().replace(" ", "_").replace("-", "_")
    word = word.split(".")[-1].removeprefix("status_code_")  # e.g. STATUS_CODE_ERROR
    if word in TIMEOUT_WORDS:
        return "TIMEOUT"
    if word in FAIL_WORDS:
        return "FAILED"
    if word in OK_WORDS:
        return "FAILED" if has_error and word in ("unset", "info") else "SUCCESS"
    return "FAILED" if has_error else "SUCCESS"


def normalize_kind(value: Any, has_tool: bool) -> str:
    if value is not None:
        word = str(value).strip().lower()
        if word in KINDS:
            return word
        if word in KIND_WORDS:
            return KIND_WORDS[word]
    return "tool" if has_tool else "agent"


def _error_type(value: Any) -> Optional[str]:
    if value in (None, "", False, 0):
        return None
    if isinstance(value, dict):
        value = value.get("type") or value.get("name") or value.get("message") or "Error"
    if value is True:
        return "Error"
    s = str(value).strip()
    # "TimeoutError: upstream did not respond" -> "TimeoutError"
    head = s.split(":", 1)[0].strip()
    return (head if head and " " not in head else s)[:100]


def parse_timestamp(value: Any) -> Optional[float]:
    """ISO 8601, or epoch in seconds / ms / µs / ns -> epoch seconds."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)) or _numeric(value):
        x = float(value)
        for scale in (1e9, 1e6, 1e3):  # ns, µs, ms
            if x > 1e11 * (scale / 1e3):
                return x / scale
        return x
    s = str(value).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        raise ValueError(f"unreadable timestamp {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _numeric(value: Any) -> bool:
    try:
        float(str(value))
        return True
    except ValueError:
        return False


def _float(value: Any, name: str) -> float:
    if value in (None, ""):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} is not a number: {value!r}")


def _add_roots(events: List[Dict[str, Any]]) -> int:
    """Give each trace without an agent span a synthesized root."""
    by_trace: Dict[str, List[Dict[str, Any]]] = {}
    for e in events:
        by_trace.setdefault(e["trace_id"], []).append(e)
    added = 0
    for trace_id, spans in by_trace.items():
        if any(s["span_kind"] == "agent" for s in spans):
            continue
        root_id = str(as_uuid(f"root:{trace_id}", "span"))
        failed = [s for s in spans if s["status"] != "SUCCESS"]
        stamps = [s["timestamp"] for s in spans if s.get("timestamp") is not None]
        for s in spans:
            if not s.get("parent_span_id"):
                s["parent_span_id"] = root_id
        events.append({
            "trace_id": trace_id,
            "span_id": root_id,
            "parent_span_id": None,
            "agent_name": spans[0]["agent_name"],
            "span_kind": "agent",
            "action_type": "act",
            "tool_name": None,
            "status": "FAILED" if failed else "SUCCESS",
            "error_type": failed[0]["error_type"] if failed else None,
            "latency_ms": sum(s["latency_ms"] for s in spans),
            "timestamp": min(stamps) if stamps else None,
            "attributes": {"synthesized": True},
            "input": {},
            "output": "",
        })
        added += 1
    return added


def summarize(result: ImportResult, n_records: int, rejected: int = 0, now: Optional[float] = None) -> Dict[str, Any]:
    """Counts, time range and the investigation window that covers the data."""
    import math
    import time as _time

    now = _time.time() if now is None else now
    events = result.events
    stamps = [e["timestamp"] for e in events if e.get("timestamp") is not None]
    iso = lambda t: datetime.fromtimestamp(t, tz=timezone.utc).isoformat().replace("+00:00", "Z")  # noqa: E731
    return {
        "records": n_records,
        "spans": len(events) - rejected,
        "runs": len({e["trace_id"] for e in events}),
        "agents": sorted({e["agent_name"] for e in events}),
        "failing_steps": sum(e["status"] != "SUCCESS" for e in events if e["span_kind"] != "agent"),
        "synthesized_roots": result.synthesized_roots,
        "skipped_count": len(result.skipped),
        "skipped": result.skipped[:20],
        "oldest": iso(min(stamps)) if stamps else None,
        "newest": iso(max(stamps)) if stamps else None,
        "suggested_minutes": max(60, math.ceil((now - min(stamps)) / 60) + 5) if stamps else 60,
    }
