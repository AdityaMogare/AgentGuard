"""Ground-truth scenario store (``AGENTGUARD_STORE=fixture``, the default when
``SPLUNK_MOCK=1``).

One scenario (``AGENTGUARD_SCENARIO``, default ``tool_runtime_error``) backs
every query, so detect, localize, correlate, anomaly detection and the MCP tools
all see the same spans. Scenario JSON stores ``t_offset`` seconds relative to
now; spans are anchored at load time so wall-clock windows include them.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from .rows import FAILED_STATUSES, RowStore  # noqa: F401  (re-exported)

SCENARIO_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "scenarios"
DEFAULT_SCENARIO = "tool_runtime_error"

_cache: Dict[str, "Scenario"] = {}


def scenario_name() -> str:
    return os.environ.get("AGENTGUARD_SCENARIO", "").strip() or DEFAULT_SCENARIO


def list_scenarios() -> List[str]:
    return sorted(p.stem for p in SCENARIO_DIR.glob("*.json"))


def scenario_spans(name: str, anchor: float) -> List[Dict[str, Any]]:
    """Span events for a scenario with absolute ``timestamp``s (SDK event shape)."""
    raw = _raw(name)
    out = []
    for row in raw["spans"]:
        span = {k: v for k, v in row.items() if k != "t_offset"}
        span["timestamp"] = anchor + float(row["t_offset"])
        out.append(span)
    return out


def _raw(name: str) -> Dict[str, Any]:
    path = SCENARIO_DIR / f"{name}.json"
    if not path.exists():
        raise ValueError(f"Unknown scenario {name!r}; available: {', '.join(list_scenarios())}")
    return json.loads(path.read_text(encoding="utf-8"))


def load_scenario(name: Optional[str] = None, *, now: Optional[float] = None) -> "Scenario":
    """Load (and cache) a scenario, anchoring ``t_offset`` timestamps at ``now``."""
    name = name or scenario_name()
    if now is None and name in _cache:
        return _cache[name]
    raw = _raw(name)
    anchor = time.time() if now is None else now
    sc = Scenario(
        name=raw["name"],
        description=raw.get("description", ""),
        expected=raw.get("expected") or {},
        anchor=anchor,
        spans=scenario_spans(name, anchor),
    )
    if now is None:
        _cache[name] = sc
    return sc


def reset_cache() -> None:
    _cache.clear()


@dataclass
class Scenario(RowStore):
    name: str
    description: str
    expected: Dict[str, Any]
    anchor: float
    spans: List[Dict[str, Any]] = field(repr=False)

    def describe(self, method: str, **kwargs: Any) -> Dict[str, Any]:
        args = ", ".join(f"{k}={v!r}" for k, v in kwargs.items() if v is not None)
        return {"store": "fixture", "query": f"fixture[{self.name}]:{method}({args})", "scenario": self.name}

    def _fetch(
        self,
        *,
        agent: Optional[str],
        statuses: Optional[Iterable[str]],
        trace_id: Optional[str],
        earliest: Optional[float],
        latest: Optional[float],
    ) -> List[Dict[str, Any]]:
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
