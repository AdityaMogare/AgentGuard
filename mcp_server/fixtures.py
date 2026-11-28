"""Compatibility shim — scenarios now live in ``tracestore.fixture``."""
from tracestore.fixture import (  # noqa: F401
    DEFAULT_SCENARIO,
    SCENARIO_DIR,
    Scenario,
    list_scenarios,
    load_scenario,
    reset_cache,
    scenario_name,
    scenario_spans,
)
