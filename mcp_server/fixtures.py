"""Ground-truth scenario store used whenever SPLUNK_MOCK=1.

One scenario (``AGENTGUARD_SCENARIO``, default ``tool_runtime_error``) backs
every mock code path — detect, localize, correlate, anomaly detection and the
MCP tools — so all of them see the same spans and agree on the numbers.

Query methods mirror the SPL they stand in for, including Splunk's behaviour
that ``stats ... by field`` drops rows where ``field`` is missing, and return
stats values as strings the way the Splunk REST API does.
"""
from __future__ import annotations

import json
import math
import os
import statistics
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

SCENARIO_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "scenarios"
DEFAULT_SCENARIO = "tool_runtime_error"
FAILED_STATUSES = ("FAILED", "TIMEOUT")
ANOMALY_BUCKET_SEC = 300
ANOMALY_RATIO = 2.0
ANOMALY_MIN_DELTA_MS = 10.0
ANOMALY_MIN_BUCKETS = 4

_cache: Dict[str, "Scenario"] = {}


def scenario_name() -> str:
    return os.environ.get("AGENTGUARD_SCENARIO", "").strip() or DEFAULT_SCENARIO


def list_scenarios() -> List[str]:
    return sorted(p.stem for p in SCENARIO_DIR.glob("*.json"))


def load_scenario(name: Optional[str] = None, *, now: Optional[float] = None) -> "Scenario":
    """Load (and cache) a scenario, anchoring ``t_offset`` timestamps at ``now``."""
    name = name or scenario_name()
    if now is None and name in _cache:
        return _cache[name]
    path = SCENARIO_DIR / f"{name}.json"
    if not path.exists():
        raise ValueError(f"Unknown scenario {name!r}; available: {', '.join(list_scenarios())}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    anchor = time.time() if now is None else now
    spans = []
    for row in raw["spans"]:
        span = {k: v for k, v in row.items() if k != "t_offset"}
        span["timestamp"] = anchor + float(row["t_offset"])
        spans.append(span)
    sc = Scenario(
        name=raw["name"],
        description=raw.get("description", ""),
        expected=raw.get("expected") or {},
        anchor=anchor,
        spans=spans,
    )
    if now is None:
        _cache[name] = sc
    return sc


def reset_cache() -> None:
    _cache.clear()


def _window(minutes: Optional[float], earliest: Optional[float], latest: Optional[float]):
    if minutes is not None:
        latest = time.time() if latest is None else latest
        earliest = latest - minutes * 60
    return earliest, latest


def _p95(values: List[float]) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[max(0, math.ceil(0.95 * len(ordered)) - 1)]


def _num(value: float) -> str:
    return str(round(value, 3))


@dataclass
class Scenario:
    name: str
    description: str
    expected: Dict[str, Any]
    anchor: float
    spans: List[Dict[str, Any]] = field(repr=False)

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
        earliest, latest = _window(minutes, earliest, latest)
        wanted = set(statuses) if statuses else None
        out = []
        for s in self.spans:
            if agent and s.get("agent_name") != agent:
                continue
            if wanted and s.get("status") not in wanted:
                continue
            if trace_id and s.get("trace_id") != trace_id:
                continue
            if earliest is not None and s["timestamp"] < earliest:
                continue
            if latest is not None and s["timestamp"] > latest:
                continue
            out.append(dict(s))
        return out

    # -- event searches (``| head N`` returns newest first) ----------------
    def search(self, *, limit: int = 50, **kw) -> List[Dict[str, Any]]:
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
    def _by_agent(self, rows: List[Dict[str, Any]]) -> "OrderedDict[str, List[Dict[str, Any]]]":
        grouped: "OrderedDict[str, List[Dict[str, Any]]]" = OrderedDict()
        for r in sorted(rows, key=lambda r: r.get("agent_name") or ""):
            if r.get("agent_name"):
                grouped.setdefault(r["agent_name"], []).append(r)
        return grouped

    def failure_rates(self, minutes: float = 60) -> List[Dict[str, Any]]:
        """anomaly.failure_rate_spl — per-agent span failure rate, sorted -failure_rate."""
        out = []
        for agent, rows in self._by_agent(self.select(minutes=minutes)).items():
            failures = [r for r in rows if r.get("status") in FAILED_STATUSES]
            out.append(
                {
                    "agent_name": agent,
                    "total": str(len(rows)),
                    "failures": str(len(failures)),
                    "error_types": sorted({r["error_type"] for r in failures if r.get("error_type")}),
                    "failure_rate": str(round(100 * len(failures) / len(rows), 2)),
                }
            )
        out.sort(key=lambda r: float(r["failure_rate"]), reverse=True)
        return out

    def health(self, minutes: float = 60) -> List[Dict[str, Any]]:
        """MCP agent_health_summary SPL."""
        out = []
        for agent, rows in self._by_agent(self.select(minutes=minutes)).items():
            failures = [r for r in rows if r.get("status") in FAILED_STATUSES]
            out.append(
                {
                    "agent_name": agent,
                    "total": str(len(rows)),
                    "success": str(sum(1 for r in rows if r.get("status") == "SUCCESS")),
                    "failures": str(len(failures)),
                    "error_types": sorted({r["error_type"] for r in failures if r.get("error_type")}),
                }
            )
        return out

    def correlation_rollup(
        self, *, agent: Optional[str], earliest: float, latest: float
    ) -> List[Dict[str, Any]]:
        """seer.correlate.correlation_spl."""
        out = []
        rows_all = self.select(agent=agent, earliest=earliest, latest=latest)
        for name, rows in self._by_agent(rows_all).items():
            failures = [r for r in rows if r.get("status") in FAILED_STATUSES]
            lats = [float(r.get("latency_ms") or 0) for r in rows]
            out.append(
                {
                    "agent_name": name,
                    "total": str(len(rows)),
                    "success": str(sum(1 for r in rows if r.get("status") == "SUCCESS")),
                    "failures": str(len(failures)),
                    "avg_latency": _num(sum(lats) / len(lats)),
                    "p95_latency": _num(_p95(lats)),
                    "error_types": sorted({r["error_type"] for r in failures if r.get("error_type")}),
                    "tools": sorted({r["tool_name"] for r in rows if r.get("tool_name")}),
                    "failure_rate": str(round(100 * len(failures) / len(rows), 2)),
                }
            )
        return out

    def error_rollup(
        self, *, agent: Optional[str], earliest: float, latest: float
    ) -> List[Dict[str, Any]]:
        """seer.correlate.error_rollup_spl — ``by agent_name error_type tool_name action_type``.

        Like Splunk, rows missing any by-field (e.g. agent spans with no
        tool_name) are dropped, so counts are failing *tool calls*.
        """
        keys = ("agent_name", "error_type", "tool_name", "action_type")
        groups: Dict[tuple, List[Dict[str, Any]]] = {}
        for r in self.select(
            agent=agent, statuses=FAILED_STATUSES, earliest=earliest, latest=latest
        ):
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
        """Stand-in for ``timechart span=5m avg(latency_ms) | anomalydetection``.

        A 5-minute bucket is anomalous when its average latency exceeds
        ``ANOMALY_RATIO`` x the agent's median bucket average (and by at least
        ``ANOMALY_MIN_DELTA_MS``). Buckets are aligned to the scenario anchor so
        results don't depend on the wall clock.
        """
        out = []
        rows_all = self.select(agent=agent, minutes=minutes, earliest=earliest, latest=latest)
        for name, rows in self._by_agent(rows_all).items():
            buckets: "OrderedDict[int, List[Dict[str, Any]]]" = OrderedDict()
            for r in sorted(rows, key=lambda r: r["timestamp"]):
                idx = math.floor((r["timestamp"] - self.anchor) / ANOMALY_BUCKET_SEC)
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
                            "_time": _num(self.anchor + i * ANOMALY_BUCKET_SEC),
                            "agent_name": name,
                            "avg_latency": _num(avg),
                            "baseline_latency": _num(median),
                            "event_count": str(len(buckets[i])),
                            "trace_ids": list(
                                OrderedDict.fromkeys(r["trace_id"] for r in buckets[i])
                            ),
                            "is_anomaly": "1",
                        }
                    )
        return out
