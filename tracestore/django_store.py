"""Django/Postgres store (``AGENTGUARD_STORE=postgres`` or ``django``).

Reads spans the AgentGuard backend ingested (``backend/api`` ``Span`` model) and
answers every question with the same aggregation as the fixture store
(``tracestore.rows``). Filters (agent, status, trace, window) are pushed into
the database; aggregation runs in Python over the rows in the window, which is
fine at investigation scale (minutes to hours of spans).

Works with whatever ``DATABASE_URL`` the backend uses (SQLite when unset).
"""
from __future__ import annotations

import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .rows import RowStore

BACKEND_DIR = Path(__file__).resolve().parents[1] / "backend"


def ensure_django() -> None:
    from django.apps import apps

    if apps.ready:
        return
    if str(BACKEND_DIR) not in sys.path:
        sys.path.insert(0, str(BACKEND_DIR))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "promptops_backend.settings")
    import django

    django.setup()


def _epoch(dt: Optional[datetime]) -> Optional[float]:
    return dt.timestamp() if dt else None


def _dt(epoch: Optional[float]) -> Optional[datetime]:
    return datetime.fromtimestamp(epoch, tz=timezone.utc) if epoch is not None else None


class DjangoStore(RowStore):
    name = "postgres"

    def __init__(self) -> None:
        ensure_django()

    def describe(self, method: str, **kwargs: Any) -> Dict[str, Any]:
        args = ", ".join(f"{k}={v!r}" for k, v in kwargs.items() if v is not None)
        return {"store": self.name, "query": f"orm:Span.{method}({args})"}

    def _fetch(
        self,
        *,
        agent: Optional[str],
        statuses: Optional[Iterable[str]],
        trace_id: Optional[str],
        earliest: Optional[float],
        latest: Optional[float],
    ) -> List[Dict[str, Any]]:
        from django.db.models import F
        from django.db.models.functions import Coalesce

        from api.agent_models import Span

        qs = Span.objects.annotate(ts=Coalesce(F("event_time"), F("created_at")))
        if agent:
            qs = qs.filter(agent_name=agent)
        if statuses:
            qs = qs.filter(status__in=list(statuses))
        if trace_id:
            qs = qs.filter(agent_run_id=trace_id)
        if earliest is not None:
            qs = qs.filter(ts__gte=_dt(earliest))
        if latest is not None:
            qs = qs.filter(ts__lte=_dt(latest))
        out = []
        for s in qs.values(
            "agent_run_id", "span_id", "parent_span_id", "agent_name", "action_type",
            "tool_name", "status", "error_type", "latency_ms", "ts", "output",
            "span_kind", "attributes", "code_function", "code_filepath",
        ):
            out.append(
                {
                    "trace_id": str(s["agent_run_id"]),
                    "span_id": str(s["span_id"]),
                    "parent_span_id": str(s["parent_span_id"]) if s["parent_span_id"] else None,
                    "agent_name": s["agent_name"],
                    "action_type": s["action_type"],
                    "tool_name": s["tool_name"],
                    "status": s["status"],
                    "error_type": s["error_type"],
                    "latency_ms": s["latency_ms"],
                    "timestamp": _epoch(s["ts"]),
                    "output": s["output"],
                    "span_kind": s["span_kind"],
                    "attributes": s["attributes"] or {},
                    "code_function": s["code_function"],
                    "code_filepath": s["code_filepath"],
                }
            )
        return out
