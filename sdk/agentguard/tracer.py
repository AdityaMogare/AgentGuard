"""Span decorators: @trace_agent, @trace_tool, @trace_retrieval, @trace_llm.

Every span carries ``span_kind`` (agent | tool | retrieval | llm) and an
``attributes`` dict with kind-specific detail, so an investigation can follow a
failure back through the LLM call to the documents it was grounded on:

* retrieval: ``query``, ``top_k``, ``documents`` [{doc_id, version, score, rank, source, snippet}]
* llm:       ``model``, ``prompt``, ``completion``, ``finish_reason``, ``context_doc_ids``

``code_function`` / ``code_filepath`` say where the traced function lives, so a
remediation can target it.
"""
import functools
import inspect
import logging
import os
import time
from typing import Any, Callable, Dict, List, Optional

from .client import get_client
from .context import (
    ensure_trace_id,
    get_agent_name,
    get_parent_span_id,
    new_span_id,
    span_context,
    trace_context,
)
from .utils import calculate_cost, count_tokens

logger = logging.getLogger("agentguard")

MAX_FIELD = 2000


def _serialize_inputs(func: Callable, args: tuple, kwargs: dict) -> Dict[str, Any]:
    sig = inspect.signature(func)
    bound = sig.bind(*args, **kwargs)
    bound.apply_defaults()
    out = {}
    for key, val in bound.arguments.items():
        try:
            out[key] = str(val)[:MAX_FIELD]
        except Exception:
            out[key] = "<unserializable>"
    return out


def _bound(func: Callable, args: tuple, kwargs: dict) -> Dict[str, Any]:
    try:
        b = inspect.signature(func).bind(*args, **kwargs)
        b.apply_defaults()
        return dict(b.arguments)
    except TypeError:
        return dict(kwargs)


def _code_location(func: Callable) -> Dict[str, Optional[str]]:
    """module:qualname and a path relative to the working directory (repo root)."""
    target = inspect.unwrap(func)
    module = getattr(target, "__module__", None) or "?"
    qualname = getattr(target, "__qualname__", getattr(target, "__name__", "?"))
    try:
        path = inspect.getsourcefile(target)
        if path:
            rel = os.path.relpath(path)
            path = rel if not rel.startswith("..") else path
    except (TypeError, OSError):
        path = None
    if module == "__main__" and path and not os.path.isabs(path) and path.endswith(".py"):
        module = path[:-3].replace(os.sep, ".")
    return {"code_function": f"{module}:{qualname}", "code_filepath": path}


def _build_span_event(
    *,
    trace_id: str,
    span_id: str,
    parent_span_id: Optional[str],
    agent_name: str,
    action_type: str,
    tool_name: Optional[str],
    status: str,
    error_type: Optional[str],
    latency_ms: float,
    inputs: Dict[str, Any],
    output: Any,
    model: Optional[str] = None,
    span_kind: str = "agent",
    attributes: Optional[Dict[str, Any]] = None,
    code: Optional[Dict[str, Optional[str]]] = None,
    prompt_tokens: Optional[int] = None,
    completion_tokens: Optional[int] = None,
) -> Dict[str, Any]:
    output_str = str(output) if output is not None else ""
    if model and prompt_tokens is None:
        prompt_tokens = count_tokens(str(inputs), model)
    if model and completion_tokens is None:
        completion_tokens = count_tokens(output_str, model)
    prompt_tokens = prompt_tokens or 0
    completion_tokens = completion_tokens or 0
    cost = calculate_cost(prompt_tokens, completion_tokens, model) if model else 0.0

    return {
        "trace_id": trace_id,
        "span_id": span_id,
        "parent_span_id": parent_span_id,
        "agent_name": agent_name,
        "action_type": action_type,
        "span_kind": span_kind,
        "tool_name": tool_name,
        "status": status,
        "error_type": error_type,
        "latency_ms": round(latency_ms, 3),
        "input": inputs,
        "output": output_str[:8000],
        "attributes": attributes or {},
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "cost": cost,
        "timestamp": time.time(),
        **(code or {}),
    }


def _traced(
    func: Callable,
    *,
    span_kind: str,
    action_type: str,
    tool_name: Optional[str],
    agent_name: Optional[str] = None,
    model: Optional[str] = None,
    on_result: Optional[Callable[[Dict[str, Any], Any], Dict[str, Any]]] = None,
) -> Callable:
    """Shared wrapper: run ``func`` inside a span and emit one event."""
    code = _code_location(func)

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        trace_id = ensure_trace_id()
        span_id = new_span_id()
        parent_span_id = get_parent_span_id()
        effective_agent = agent_name or get_agent_name() or "unknown_agent"
        inputs = _serialize_inputs(func, args, kwargs)
        bound = _bound(func, args, kwargs)
        start = time.perf_counter()
        status, error_type, output = "SUCCESS", None, None

        with span_context(span_id):
            try:
                output = func(*args, **kwargs)
                return output
            except TimeoutError:
                status, error_type = "TIMEOUT", "TimeoutError"
                raise
            except Exception as exc:
                status, error_type = "FAILED", type(exc).__name__
                raise
            finally:
                latency_ms = (time.perf_counter() - start) * 1000.0
                extra: Dict[str, Any] = {}
                if on_result is not None:
                    try:
                        extra = on_result(bound, output) or {}
                    except Exception as exc:  # attributes must never break the caller
                        logger.debug("attribute capture failed: %s", exc)
                event = _build_span_event(
                    trace_id=trace_id,
                    span_id=span_id,
                    parent_span_id=parent_span_id,
                    agent_name=effective_agent,
                    action_type=action_type,
                    tool_name=tool_name,
                    status=status,
                    error_type=error_type,
                    latency_ms=latency_ms,
                    inputs=inputs,
                    output=extra.pop("_output", output),
                    model=model,
                    span_kind=span_kind,
                    attributes=extra.pop("attributes", None),
                    code=code,
                    prompt_tokens=extra.pop("prompt_tokens", None),
                    completion_tokens=extra.pop("completion_tokens", None),
                )
                try:
                    get_client().log_span(event)
                except Exception as exc:
                    logger.error("Failed to queue %s span: %s", span_kind, exc)

    return wrapper


def trace_agent(agent_name: str, action_type: str = "observe"):
    """Decorator for an agent's top-level step. Starts or continues a trace."""

    def decorator(func: Callable):
        inner = _traced(func, span_kind="agent", action_type=action_type, tool_name=None, agent_name=agent_name)

        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            from .context import get_trace_id, new_trace_id

            if get_trace_id() is None:
                with trace_context(new_trace_id(), agent_name):
                    return inner(*args, **kwargs)
            return inner(*args, **kwargs)

        return wrapper

    return decorator


def trace_tool(tool_name: str, action_type: str = "tool"):
    """Decorator for a tool call under an agent."""

    def decorator(func: Callable):
        return _traced(func, span_kind="tool", action_type=action_type, tool_name=tool_name)

    return decorator


def _doc_view(doc: Any, rank: int) -> Dict[str, Any]:
    d = doc if isinstance(doc, dict) else {"doc_id": str(doc)}
    text = d.get("text") or d.get("snippet") or d.get("content") or ""
    return {
        "doc_id": d.get("doc_id") or d.get("id"),
        "version": d.get("version"),
        "score": d.get("score"),
        "rank": rank,
        "source": d.get("source"),
        "snippet": str(text)[:200],
    }


def doc_ref(doc: Dict[str, Any]) -> str:
    """Canonical ``doc_id@vN`` reference used in llm ``context_doc_ids``."""
    ver = doc.get("version")
    return f"{doc.get('doc_id') or doc.get('id')}@v{ver}" if ver is not None else str(doc.get("doc_id") or doc.get("id"))


def trace_retrieval(name: str = "retrieval", action_type: str = "retrieve"):
    """Decorator for a retriever. The function's first argument (or ``query=``)
    is recorded as the query; its return value — a list of documents (dicts with
    ``doc_id``/``id``, ``version``, ``score``, ``text``) — as ranked results."""

    def on_result(bound: Dict[str, Any], output: Any) -> Dict[str, Any]:
        query = bound.get("query")
        if query is None and bound:
            query = next(iter(bound.values()))
        docs = output if isinstance(output, (list, tuple)) else []
        return {
            "attributes": {
                "query": str(query)[:MAX_FIELD] if query is not None else None,
                "top_k": bound.get("top_k", len(docs)),
                "documents": [_doc_view(d, i + 1) for i, d in enumerate(docs)],
            },
            "_output": f"{len(docs)} documents",
        }

    def decorator(func: Callable):
        return _traced(func, span_kind="retrieval", action_type=action_type, tool_name=name, on_result=on_result)

    return decorator


def trace_llm(model: str, name: str = "llm.generate", action_type: str = "generate"):
    """Decorator for an LLM call. Records ``prompt``/``messages``, the completion
    (a str, or a dict with ``completion``/``finish_reason``), real token counts,
    and ``context_doc_ids`` from a ``context=`` argument holding retrieved docs."""

    def on_result(bound: Dict[str, Any], output: Any) -> Dict[str, Any]:
        prompt = bound.get("prompt", bound.get("messages"))
        context = bound.get("context") or bound.get("documents") or []
        if isinstance(output, dict):
            completion = output.get("completion") or output.get("text") or ""
            finish = output.get("finish_reason")
        else:
            completion, finish = ("" if output is None else str(output)), None
        prompt_text = str(prompt or "")
        return {
            "attributes": {
                "model": model,
                "prompt": prompt_text[:MAX_FIELD],
                "completion": str(completion)[:MAX_FIELD],
                "finish_reason": finish,
                "context_doc_ids": [doc_ref(d) for d in context if isinstance(d, dict)],
            },
            "prompt_tokens": count_tokens(prompt_text, model),
            "completion_tokens": count_tokens(str(completion), model),
            "_output": completion,
        }

    def decorator(func: Callable):
        return _traced(func, span_kind="llm", action_type=action_type, tool_name=name, model=model, on_result=on_result)

    return decorator


def run_agent(agent_name: str, func: Callable, *args, **kwargs):
    """Run a callable as a root agent (new trace_id)."""
    from .context import new_trace_id

    trace_id = new_trace_id()
    with trace_context(trace_id, agent_name, reset_on_exit=True):
        wrapped = trace_agent(agent_name=agent_name, action_type="observe")(func)
        return wrapped(*args, **kwargs)
