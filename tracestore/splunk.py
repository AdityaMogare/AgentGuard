"""Splunk store (``AGENTGUARD_STORE=splunk``): every query is SPL composed here
from parameters — a model never writes SPL."""
from __future__ import annotations

import os
from typing import Any, Dict, Iterable, List, Optional

from mcp_server import splunk_client

SearchError = splunk_client.SearchError


# -- SPL builders --------------------------------------------------------------

def base() -> str:
    return splunk_client.trace_base_filter()


def _agent(agent: Optional[str]) -> str:
    return f' agent_name="{agent}"' if agent else ""


def _statuses(statuses: Optional[Iterable[str]]) -> str:
    statuses = list(statuses or [])
    if not statuses:
        return ""
    return " (" + " OR ".join(f'status="{s}"' for s in statuses) + ")"


def _epoch_bounds(earliest: float, latest: float) -> tuple:
    if latest < earliest:
        earliest, latest = latest, earliest
    if latest - earliest < 1.0:
        latest = earliest + 1.0
    return earliest, latest


def window_filter(earliest_epoch: float, latest_epoch: float) -> str:
    earliest_epoch, latest_epoch = _epoch_bounds(earliest_epoch, latest_epoch)
    return f"earliest={int(earliest_epoch)} latest={int(latest_epoch) + 1}"


def _time(minutes: Optional[float] = None, earliest: Optional[float] = None, latest: Optional[float] = None) -> str:
    if earliest is not None and latest is not None:
        return window_filter(earliest, latest)
    return f"earliest=-{int(minutes or 60)}m"


def search_spl(*, agent=None, statuses=None, trace_id=None, minutes=None, earliest=None, latest=None, limit=50) -> str:
    tid = f' trace_id="{trace_id}"' if trace_id else ""
    when = "" if trace_id and minutes is None and earliest is None else " " + _time(minutes, earliest, latest)
    return f"search {base()}{_agent(agent)}{_statuses(statuses)}{tid}{when} | sort -timestamp | head {limit}"


def slowest_spl(*, agent=None, minutes=60, limit=20) -> str:
    return f"search {base()}{_agent(agent)} earliest=-{int(minutes)}m | sort -latency_ms | head {limit}"


def failure_rate_spl(minutes: int = 60) -> str:
    return (
        f"search {base()} earliest=-{int(minutes)}m "
        "| stats count as total "
        'count(eval(status="FAILED" OR status="TIMEOUT")) as failures '
        "values(error_type) as error_types "
        "by agent_name "
        "| eval failure_rate=round(100*failures/total, 2) "
        "| sort -failure_rate"
    )


def health_spl(minutes: int = 60) -> str:
    return (
        f"search {base()} earliest=-{int(minutes)}m "
        "| stats count as total "
        'count(eval(status="SUCCESS")) as success '
        'count(eval(status="FAILED" OR status="TIMEOUT")) as failures '
        "values(error_type) as error_types by agent_name"
    )


def correlation_spl(agent_name: Optional[str], earliest_epoch: float, latest_epoch: float) -> str:
    return (
        f"search {base()}{_agent(agent_name)} {window_filter(earliest_epoch, latest_epoch)} "
        "| stats count as total "
        'count(eval(status="SUCCESS")) as success '
        'count(eval(status="FAILED" OR status="TIMEOUT")) as failures '
        "avg(latency_ms) as avg_latency "
        "p95(latency_ms) as p95_latency "
        "values(error_type) as error_types "
        "values(tool_name) as tools "
        "by agent_name "
        "| eval failure_rate=if(total>0, round(100*failures/total, 2), 0)"
    )


def error_rollup_spl(agent_name: Optional[str], earliest_epoch: float, latest_epoch: float) -> str:
    return (
        f"search {base()}{_agent(agent_name)} (status=FAILED OR status=TIMEOUT) "
        f"{window_filter(earliest_epoch, latest_epoch)} "
        "| stats count as error_count values(trace_id) as trace_ids "
        "by agent_name error_type tool_name action_type "
        "| sort -error_count"
    )


def baseline_anomaly_spl(agent_name: Optional[str] = None, minutes: int = 60, *, earliest=None, latest=None) -> str:
    """Per-agent 5-minute latency buckets vs the agent's median bucket — the same
    rule ``tracestore.rows.RowStore.anomalies`` applies. Returns one row per
    anomalous bucket *with* agent_name (timechart|anomalydetection does not)."""
    return (
        f"search {base()}{_agent(agent_name)} {_time(minutes, earliest, latest)} "
        "| bin _time span=5m "
        "| stats avg(latency_ms) as avg_latency count as event_count values(trace_id) as trace_ids by _time agent_name "
        "| eventstats count as buckets median(avg_latency) as baseline_latency by agent_name "
        "| where buckets>=4 AND avg_latency > 2*baseline_latency AND avg_latency - baseline_latency > 10 "
        "| eval is_anomaly=1 "
        "| table _time agent_name avg_latency baseline_latency event_count trace_ids is_anomaly"
    )


def mltk_density_spl(agent_name: Optional[str] = None, minutes: int = 60) -> str:
    model = os.environ.get("AGENTGUARD_MLTK_MODEL", "agentguard_latency_density")
    return (
        f"search {base()}{_agent(agent_name)} earliest=-{int(minutes)}m "
        f"| fit DensityFunction latency_ms as anomaly_score into {model} "
        f"| apply {model} "
        "| eval is_anomaly=if(anomaly_score>0.75, 1, 0) "
        "| where is_anomaly=1 "
        "| table _time agent_name latency_ms status anomaly_score is_anomaly trace_id"
    )


# -- store ---------------------------------------------------------------------

def _with_raw(row: Dict[str, Any]) -> Dict[str, Any]:
    """Event searches return the HEC event as ``_raw`` JSON; nested fields like
    ``attributes.documents`` only survive intact there, so merge it back in."""
    raw = row.get("_raw")
    if not isinstance(raw, str) or not raw.startswith("{"):
        return row
    try:
        import json

        event = json.loads(raw)
    except ValueError:
        return row
    return {**row, **event} if isinstance(event, dict) else row


class SplunkStore:
    name = "splunk"

    def _run(self, spl: str, count: int = 100) -> List[Dict[str, Any]]:
        rows, _ = splunk_client.run_search(spl, count=count)
        return [_with_raw(r) for r in rows]

    def anomaly_engine(self) -> str:
        try:
            if splunk_client.check_mltk_installed():
                return "mltk"
        except Exception:
            pass
        return "baseline"

    def _anomaly_spl(self, agent, minutes, earliest, latest) -> str:
        if self.anomaly_engine() == "mltk" and earliest is None:
            return mltk_density_spl(agent, minutes=max(int(minutes or 60), 60))
        return baseline_anomaly_spl(agent, int(minutes or 60), earliest=earliest, latest=latest)

    def describe(self, method: str, **kw: Any) -> Dict[str, Any]:
        spl = {
            "search": lambda: search_spl(**kw),
            "trace": lambda: search_spl(trace_id=kw.get("trace_id"), limit=kw.get("limit", 50)),
            "slowest": lambda: slowest_spl(**kw),
            "failure_rates": lambda: failure_rate_spl(kw.get("minutes", 60)),
            "health": lambda: health_spl(kw.get("minutes", 60)),
            "correlation_rollup": lambda: correlation_spl(kw.get("agent"), kw["earliest"], kw["latest"]),
            "error_rollup": lambda: error_rollup_spl(kw.get("agent"), kw["earliest"], kw["latest"]),
            "anomalies": lambda: self._anomaly_spl(
                kw.get("agent"), kw.get("minutes"), kw.get("earliest"), kw.get("latest")
            ),
        }[method]()
        return {"store": self.name, "query": spl}

    def search(self, *, limit: int = 50, **kw: Any) -> List[Dict[str, Any]]:
        return self._run(search_spl(limit=limit, **kw), count=limit)

    def trace(self, trace_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        return self._run(search_spl(trace_id=trace_id, limit=limit), count=limit)

    def slowest(self, *, agent: Optional[str], minutes: float, limit: int = 20) -> List[Dict[str, Any]]:
        return self._run(slowest_spl(agent=agent, minutes=minutes, limit=limit), count=limit)

    def failure_rates(self, minutes: float = 60) -> List[Dict[str, Any]]:
        return self._run(failure_rate_spl(int(minutes)), count=50)

    def health(self, minutes: float = 60) -> List[Dict[str, Any]]:
        return self._run(health_spl(int(minutes)), count=50)

    def correlation_rollup(self, *, agent, earliest, latest) -> List[Dict[str, Any]]:
        return self._run(correlation_spl(agent, earliest, latest), count=50)

    def error_rollup(self, *, agent, earliest, latest) -> List[Dict[str, Any]]:
        return self._run(error_rollup_spl(agent, earliest, latest), count=50)

    def anomalies(self, *, agent=None, minutes=None, earliest=None, latest=None) -> List[Dict[str, Any]]:
        return self._run(self._anomaly_spl(agent, minutes, earliest, latest), count=100)
