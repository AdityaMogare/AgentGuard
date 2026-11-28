__version__ = "0.1.0"

from .client import AgentGuardClient, configure, get_client
from .context import (
    ensure_trace_id,
    get_trace_id,
    new_trace_id,
    trace_context,
)
from .tracer import doc_ref, run_agent, trace_agent, trace_llm, trace_retrieval, trace_tool

__all__ = [
    "__version__",
    "AgentGuardClient",
    "configure",
    "get_client",
    "trace_agent",
    "trace_tool",
    "trace_retrieval",
    "trace_llm",
    "doc_ref",
    "run_agent",
    "trace_context",
    "ensure_trace_id",
    "get_trace_id",
    "new_trace_id",
]
