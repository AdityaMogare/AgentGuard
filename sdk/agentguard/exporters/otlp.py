"""OTLP/HTTP (JSON) span exporter — send AgentGuard spans to any OpenTelemetry
backend: Jaeger, Grafana Tempo, Honeycomb, Langfuse, an OTel Collector…

No OpenTelemetry packages needed: spans are encoded as OTLP JSON
(``ExportTraceServiceRequest``) and POSTed to ``<endpoint>/v1/traces``.

Configuration follows the OTel env conventions:
  OTEL_EXPORTER_OTLP_TRACES_ENDPOINT   full URL (wins), e.g. http://localhost:4318/v1/traces
  OTEL_EXPORTER_OTLP_ENDPOINT          base URL; "/v1/traces" is appended
  OTEL_EXPORTER_OTLP_HEADERS           "k1=v1,k2=v2" (e.g. Authorization=Basic …)
  OTEL_SERVICE_NAME                    resource service.name (default "agentguard")

Attribute mapping uses the OpenTelemetry GenAI semantic conventions where they
exist (``gen_ai.*``) and ``agentguard.*`` for the rest. IDs: the SDK's UUID
trace_id maps to the 128-bit OTel trace ID; span IDs use the UUID's low 64 bits.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import uuid
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

import requests

from .base import SpanExporter

logger = logging.getLogger("agentguard")

SPAN_KIND_INTERNAL = 1
SPAN_KIND_CLIENT = 3
STATUS_OK, STATUS_ERROR = 1, 2

OPERATION = {"agent": "invoke_agent", "tool": "execute_tool", "llm": "chat", "retrieval": "retrieval"}


def _hex_id(value: Optional[str], nbytes: int) -> str:
    if not value:
        return ""
    try:
        n = uuid.UUID(str(value)).int
    except ValueError:
        n = int(str(value).replace("-", "")[-nbytes * 2:], 16)
    return format(n & ((1 << (nbytes * 8)) - 1), f"0{nbytes * 2}x")


def _any(value: Any) -> Dict[str, Any]:
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_any(v) for v in value]}}
    return {"stringValue": str(value)}


def _attrs(pairs: Dict[str, Any]) -> List[Dict[str, Any]]:
    return [{"key": k, "value": _any(v)} for k, v in pairs.items() if v not in (None, "", [], {})]


def _parse_headers(raw: str) -> Dict[str, str]:
    out = {}
    for part in (raw or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = unquote(v.strip())
    return out


def resolve_endpoint(endpoint: Optional[str] = None) -> Optional[str]:
    if endpoint:
        return endpoint if endpoint.rstrip("/").endswith("/v1/traces") else endpoint.rstrip("/") + "/v1/traces"
    full = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "").strip()
    if full:
        return full
    base = os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    return base.rstrip("/") + "/v1/traces" if base else None


def to_otlp_span(event: Dict[str, Any]) -> Dict[str, Any]:
    """Map one AgentGuard span event to an OTLP JSON span."""
    kind = event.get("span_kind") or ("tool" if event.get("tool_name") else "agent")
    a = event.get("attributes") if isinstance(event.get("attributes"), dict) else {}
    end_ns = int(float(event.get("timestamp") or 0) * 1e9)
    start_ns = end_ns - int(float(event.get("latency_ms") or 0) * 1e6)
    name_target = a.get("model") if kind == "llm" else (event.get("tool_name") or event.get("agent_name"))
    attributes = {
        "gen_ai.operation.name": OPERATION.get(kind, kind),
        "gen_ai.agent.name": event.get("agent_name"),
        "agentguard.span_kind": kind,
        "agentguard.action_type": event.get("action_type"),
        "agentguard.status": event.get("status"),
        "error.type": event.get("error_type"),
        "code.function.name": event.get("code_function"),
        "code.file.path": event.get("code_filepath"),
    }
    if kind in ("tool", "retrieval"):
        attributes["gen_ai.tool.name"] = event.get("tool_name")
    if kind == "llm":
        attributes.update(
            {
                "gen_ai.request.model": a.get("model"),
                "gen_ai.usage.input_tokens": int(event.get("prompt_tokens") or 0),
                "gen_ai.usage.output_tokens": int(event.get("completion_tokens") or 0),
                "gen_ai.response.finish_reasons": [a["finish_reason"]] if a.get("finish_reason") else None,
                "agentguard.llm.prompt": a.get("prompt"),
                "agentguard.llm.completion": a.get("completion"),
                "agentguard.llm.context_doc_ids": list(a.get("context_doc_ids") or []),
            }
        )
    if kind == "retrieval":
        docs = a.get("documents") or []
        attributes.update(
            {
                "agentguard.retrieval.query": a.get("query"),
                "agentguard.retrieval.top_k": a.get("top_k"),
                "agentguard.retrieval.document_ids": [
                    f"{d.get('doc_id')}@v{d.get('version')}" if d.get("version") is not None else str(d.get("doc_id"))
                    for d in docs
                ],
                "agentguard.retrieval.documents": json.dumps(docs, default=str),
            }
        )
    failed = event.get("status") in ("FAILED", "TIMEOUT")
    span = {
        "traceId": _hex_id(event.get("trace_id"), 16),
        "spanId": _hex_id(event.get("span_id"), 8),
        "name": f"{OPERATION.get(kind, kind)} {name_target}".strip(),
        "kind": SPAN_KIND_INTERNAL if kind == "agent" else SPAN_KIND_CLIENT,
        "startTimeUnixNano": str(start_ns),
        "endTimeUnixNano": str(end_ns),
        "attributes": _attrs(attributes),
        "status": {"code": STATUS_ERROR, "message": event.get("error_type") or ""} if failed else {"code": STATUS_OK},
    }
    parent = _hex_id(event.get("parent_span_id"), 8)
    if parent:
        span["parentSpanId"] = parent
    return span


def build_request(events: List[Dict[str, Any]], service_name: str = "agentguard") -> Dict[str, Any]:
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": _attrs({"service.name": service_name, "telemetry.sdk.name": "agentguard"})},
                "scopeSpans": [{"scope": {"name": "agentguard"}, "spans": [to_otlp_span(e) for e in events]}],
            }
        ]
    }


class OTLPExporter(SpanExporter):
    """Buffers spans and POSTs OTLP JSON batches. ``flush()`` sends what's buffered
    (the client calls it when the worker stops)."""

    def __init__(
        self,
        endpoint: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        service_name: Optional[str] = None,
        batch_size: int = 20,
        timeout: float = 5.0,
    ):
        self.endpoint = resolve_endpoint(endpoint)
        if not self.endpoint:
            raise ValueError("OTLP endpoint not set (pass endpoint= or OTEL_EXPORTER_OTLP_ENDPOINT)")
        self.headers = {"Content-Type": "application/json"}
        self.headers.update(_parse_headers(os.environ.get("OTEL_EXPORTER_OTLP_HEADERS", "")))
        self.headers.update(headers or {})
        self.service_name = service_name or os.environ.get("OTEL_SERVICE_NAME", "agentguard")
        self.batch_size = max(1, batch_size)
        self.timeout = timeout
        self._buf: List[Dict[str, Any]] = []
        self._lock = threading.Lock()

    def export(self, event: Dict[str, Any]) -> None:
        with self._lock:
            self._buf.append(event)
            full = len(self._buf) >= self.batch_size
        if full:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            batch, self._buf = self._buf, []
        if not batch:
            return
        try:
            resp = requests.post(
                self.endpoint,
                data=json.dumps(build_request(batch, self.service_name)),
                headers=self.headers,
                timeout=self.timeout,
            )
            if resp.status_code >= 300:
                logger.warning("OTLP export returned %s: %s", resp.status_code, resp.text[:300])
        except requests.RequestException as exc:
            logger.error("OTLP export failed: %s", exc)
