"""Aggregation shared by every row-backed store (fixture scenarios, Django/Postgres).

Subclasses only implement ``_fetch`` (raw span rows matching simple filters);
every question an investigation asks — failure rates, error rollups, anomalies —
is answered here, so two stores holding the same spans give identical answers.

Semantics mirror the SPL in ``tracestore.splunk``: ``stats ... by field`` drops
rows missing that field, event searches return newest first, and stats values
come back as strings the way the Splunk REST API returns them.
"""
from __future__ import annotations

import math
import statistics
import time
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Optional, Tuple

FAILED_STATUSES = ("FAILED", "TIMEOUT")
ANOMALY_BUCKET_SEC = 300
ANOMALY_RATIO = 2.0
ANOMALY_MIN_DELTA_MS = 10.0
ANOMALY_MIN_BUCKETS = 4

SPAN_FIELDS = (
    "trace_id",
    "span_id",
    "parent_span_id",
    "agent_name",
    "action_type",
    "tool_name",
    "status",
    "error_type",
    "latency_ms",
    "timestamp",
)


def window(
    minutes: Optional[float] = None,
    earliest: Optional[float] = None,
    latest: Optional[float] = None,
) -> Tuple[Optional[float], Optional[float]]:
    if minutes is not None:
        latest = time.time() if latest is None else latest
        earliest = latest - minutes * 60
    return earliest, latest


def p95(values: List[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def num(value: float) -> str:
    return str(round(value, 3))


class RowStore:
    """Base class: everything except fetching rows."""

    name: str  # set by subclasses

    # -- implement in subclasses ------------------------------------------
    def _fetch(
        self,
        *,
        agent: Optional[str],
        statuses: Optional[Iterable[str]],
        trace_id: Optional[str],
        earliest: Optional[float],
        latest: Optional[float],
    ) -> List[Dict[str, Any]]:
        raise NotImplementedError

    def describe(self, method: str, **kwargs: Any) -> Dict[str, Any]:
        """Provenance for the ledger: which store answered which query."""
        args = ", ".join(f"{k}={v!r}" for k, v in kwargs.items() if v is not None)
        return {"store": self.name, "query": f"{self.name}:{method}({args})"}

    # -- raw selection -----------------------------------------------------
    def select(
        self,
        *,
        agent: Optional[str] = None,
        statuses: Optional[Iterable[str]] = None,
        trace_id: Optional[str] = None,
        minutes: Optional[float] = None,
        earliest: Optional[float] = None,
        latest: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        earliest, latest = window(minutes, earliest, latest)
        return self._fetch(
            agent=agent,
            statuses=tuple(statuses) if statuses else None,
            trace_id=trace_id,
            earliest=earliest,
            latest=latest,
        )

    # -- event searches (``| head N`` returns newest first) ----------------
    def search(self, *, limit: int = 50, **kw: Any) -> List[Dict[str, Any]]:
        rows = self.select(**kw)
        rows.sort(key=lambda r: r["timestamp"], reverse=True)
        return rows[:limit]

    def trace(self, trace_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        return self.search(trace_id=trace_id, limit=limit)

    def slowest(self, *, agent: Optional[str], minutes: float, limit: int = 20) -> List[Dict[str, Any]]:
        rows = self.select(agent=agent, minutes=minutes)
        rows.sort(key=lambda r: float(r.get("latency_ms") or 0), reverse=True)
        return rows[:limit]

    # -- stats ---------------------------------------------------------------
    @staticmethod
    def _by_agent(rows: List[Dict[str, Any]]) -> "OrderedDict[str, List[Dict[str, Any]]]":
        grouped: "OrderedDict[str, List[Dict[str, Any]]]" = OrderedDict()
        for r in sorted(rows, key=lambda r: r.get("agent_name") or ""):
            if r.get("agent_name"):
                grouped.setdefault(r["agent_name"], []).append(r)
        return grouped

    @staticmethod
    def _error_types(rows: List[Dict[str, Any]]) -> List[str]:
        return sorted({r["error_type"] for r in rows if r.get("error_type")})

    def failure_rates(self, minutes: float = 60) -> List[Dict[str, Any]]:
        """Per-agent span failure rate, sorted -failure_rate."""
        out = []
        for agent, rows in self._by_agent(self.select(minutes=minutes)).items():
            failures = [r for r in rows if r.get("status") in FAILED_STATUSES]
            out.append(
                {
                    "agent_name": agent,
                    "total": str(len(rows)),
                    "failures": str(len(failures)),
                    "error_types": self._error_types(failures),
                    "failure_rate": str(round(100 * len(failures) / len(rows), 2)),
                }
            )
        out.sort(key=lambda r: float(r["failure_rate"]), reverse=True)
        return out

    def health(self, minutes: float = 60) -> List[Dict[str, Any]]:
        out = []
        for agent, rows in self._by_agent(self.select(minutes=minutes)).items():
            failures = [r for r in rows if r.get("status") in FAILED_STATUSES]
            out.append(
                {
                    "agent_name": agent,
                    "total": str(len(rows)),
                    "success": str(sum(1 for r in rows if r.get("status") == "SUCCESS")),
                    "failures": str(len(failures)),
                    "error_types": self._error_types(failures),
                }
            )
        return out

    def correlation_rollup(
        self, *, agent: Optional[str], earliest: float, latest: float
    ) -> List[Dict[str, Any]]:
        out = []
        for name, rows in self._by_agent(
            self.select(agent=agent, earliest=earliest, latest=latest)
        ).items():
            failures = [r for r in rows if r.get("status") in FAILED_STATUSES]
            lats = [float(r.get("latency_ms") or 0) for r in rows]
            out.append(
                {
                    "agent_name": name,
                    "total": str(len(rows)),
                    "success": str(sum(1 for r in rows if r.get("status") == "SUCCESS")),
                    "failures": str(len(failures)),
                    "avg_latency": num(sum(lats) / len(lats)),
                    "p95_latency": num(p95(lats)),
                    "error_types": self._error_types(failures),
                    "tools": sorted({r["tool_name"] for r in rows if r.get("tool_name")}),
                    "failure_rate": str(round(100 * len(failures) / len(rows), 2)),
                }
            )
        return out

    def error_rollup(
        self, *, agent: Optional[str], earliest: float, latest: float
    ) -> List[Dict[str, Any]]:
        """``stats count by agent_name error_type tool_name action_type`` — rows
        missing a by-field (agent spans have no tool_name) are dropped, so counts
        are failing tool calls."""
        keys = ("agent_name", "error_type", "tool_name", "action_type")
        groups: Dict[tuple, List[Dict[str, Any]]] = {}
        for r in self.select(agent=agent, statuses=FAILED_STATUSES, earliest=earliest, latest=latest):
            if not all(r.get(k) for k in keys):
                continue
            groups.setdefault(tuple(r[k] for k in keys), []).append(r)
        out = []
        for key, rows in groups.items():
            trace_ids = list(OrderedDict.fromkeys(r["trace_id"] for r in rows))
            out.append({**dict(zip(keys, key)), "error_count": str(len(rows)), "trace_ids": trace_ids})
        out.sort(key=lambda r: int(r["error_count"]), reverse=True)
        return out

    def anomalies(
        self,
        *,
        agent: Optional[str] = None,
        minutes: Optional[float] = None,
        earliest: Optional[float] = None,
        latest: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """A 5-minute bucket is anomalous when its average latency exceeds
        ``ANOMALY_RATIO`` x the agent's median bucket average (and by at least
        ``ANOMALY_MIN_DELTA_MS``). Same rule as ``tracestore.splunk.baseline_anomaly_spl``.
        Buckets are aligned to the end of the window."""
        earliest, latest = window(minutes, earliest, latest)
        end = latest if latest is not None else time.time()
        out = []
        for name, rows in self._by_agent(
            self.select(agent=agent, earliest=earliest, latest=latest)
        ).items():
            buckets: "OrderedDict[int, List[Dict[str, Any]]]" = OrderedDict()
            for r in sorted(rows, key=lambda r: r["timestamp"]):
                idx = math.floor((r["timestamp"] - end) / ANOMALY_BUCKET_SEC)
                buckets.setdefault(idx, []).append(r)
            if len(buckets) < ANOMALY_MIN_BUCKETS:
                continue
            avgs = {
                i: sum(float(r.get("latency_ms") or 0) for r in b) / len(b)
                for i, b in buckets.items()
            }
            median = statistics.median(avgs.values())
            for i, avg in avgs.items():
                if avg > median * ANOMALY_RATIO and avg - median > ANOMALY_MIN_DELTA_MS:
                    out.append(
                        {
                            "_time": num(end + i * ANOMALY_BUCKET_SEC),
                            "agent_name": name,
                            "avg_latency": num(avg),
                            "baseline_latency": num(median),
                            "event_count": str(len(buckets[i])),
                            "trace_ids": list(OrderedDict.fromkeys(r["trace_id"] for r in buckets[i])),
                            "is_anomaly": "1",
                        }
                    )
        return out

    def anomaly_engine(self) -> str:
        return "baseline"
