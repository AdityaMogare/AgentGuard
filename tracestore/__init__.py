"""Where investigation evidence comes from.

Every consumer (seer, the MCP server, anomaly helpers) asks one ``TraceStore``
the same questions; ``AGENTGUARD_STORE`` picks the backend:

* ``fixture``  — ground-truth scenarios (default when ``SPLUNK_MOCK=1``)
* ``splunk``   — SPL over Splunk REST (default when ``SPLUNK_MOCK=0``)
* ``postgres`` / ``django`` — spans ingested by the AgentGuard backend

Methods (all return lists of row dicts; stats values are strings):
``search``, ``trace``, ``slowest``, ``failure_rates``, ``health``,
``correlation_rollup``, ``error_rollup``, ``anomalies``; plus
``describe(method, **kw)`` → ``{"store", "query"}`` for the ledger and
``anomaly_engine()``.
"""
from __future__ import annotations

import os
from typing import Any, Protocol


class TraceStore(Protocol):  # pragma: no cover - typing only
    name: str

    def describe(self, method: str, **kw: Any) -> dict: ...
    def search(self, *, limit: int = 50, **kw: Any) -> list: ...
    def trace(self, trace_id: str, limit: int = 50) -> list: ...
    def slowest(self, *, agent, minutes, limit: int = 20) -> list: ...
    def failure_rates(self, minutes: float = 60) -> list: ...
    def health(self, minutes: float = 60) -> list: ...
    def correlation_rollup(self, *, agent, earliest, latest) -> list: ...
    def error_rollup(self, *, agent, earliest, latest) -> list: ...
    def anomalies(self, *, agent=None, minutes=None, earliest=None, latest=None) -> list: ...
    def anomaly_engine(self) -> str: ...


class StoreError(Exception):
    """A store could not answer (Splunk search failed, DB unreachable, …)."""


def store_name() -> str:
    explicit = os.environ.get("AGENTGUARD_STORE", "").strip().lower()
    if explicit:
        return {"django": "postgres", "mock": "fixture"}.get(explicit, explicit)
    return "fixture" if os.environ.get("SPLUNK_MOCK", "1").strip() == "1" else "splunk"


def get_store() -> TraceStore:
    name = store_name()
    if name == "fixture":
        from .fixture import load_scenario

        return load_scenario()
    if name == "splunk":
        from .splunk import SplunkStore

        return SplunkStore()
    if name == "postgres":
        from .django_store import DjangoStore

        return DjangoStore()
    raise ValueError(f"Unknown AGENTGUARD_STORE={name!r} (fixture|splunk|postgres)")


def call(store: TraceStore, method: str, **kw: Any) -> dict:
    """Run one query and return ``{"rows", "store", "query", ...}`` — or
    ``{"rows": [], "error", ...}`` when the store fails."""
    meta = {"store": getattr(store, "name", "?")}
    try:
        meta.update(store.describe(method, **kw))
    except Exception as exc:  # describing must never break a query
        meta["query"] = f"{method}({kw}) [describe failed: {exc}]"
    try:
        return {**meta, "rows": getattr(store, method)(**kw)}
    except Exception as exc:
        return {**meta, "rows": [], "error": f"{type(exc).__name__}: {exc}"}
