# AgentGuard SDK

```bash
pip install "git+https://github.com/AdityaMogare/AgentGuard.git#subdirectory=sdk"
```

Not published on PyPI yet. From a clone of the repo: `pip install -e sdk/`.

Instruments multi-agent systems and streams spans to **Splunk HEC** (primary) and an optional **Django** backend mirror.

## Quick start

```python
import agentguard

agentguard.configure()  # reads SPLUNK_HEC_URL, SPLUNK_HEC_TOKEN, AGENTGUARD_BACKEND_URL

from agentguard import trace_agent, trace_tool

@trace_tool(tool_name="psutil.cpu_percent")
def read_cpu():
    import psutil
    return psutil.cpu_percent()

@trace_agent(agent_name="cpu_monitor", action_type="observe")
def monitor_cycle():
    return {"cpu": read_cpu()}
```

## Retrieval and LLM spans

```python
from agentguard import trace_agent, trace_llm, trace_retrieval, trace_tool

@trace_retrieval("kb.search")              # records query + ranked documents
def search(query, top_k=4):
    return [{"doc_id": "kb/disk-policy", "version": 2, "score": 0.88, "text": "..."}]

@trace_llm(model="gpt-4o-mini")            # records prompt, completion, tokens,
def answer(prompt, context):               # and context_doc_ids from `context=`
    return {"completion": "...", "finish_reason": "stop"}
```

Every span has `span_kind` (`agent` / `tool` / `retrieval` / `llm`), `attributes`
(retrieval: `query`, `documents[{doc_id, version, score, rank, source, snippet}]`;
llm: `model`, `prompt`, `completion`, `finish_reason`, `context_doc_ids` as
`doc_id@vN`) and `code_function` / `code_filepath`.

Scrub or drop spans before export: `agentguard.configure(redact=lambda e: e)` —
return a modified event, or `None` to drop it.

## OpenTelemetry export

Set `OTEL_EXPORTER_OTLP_ENDPOINT` (e.g. `http://localhost:4318`) — or call
`configure(otlp_endpoint=...)` — and spans are also sent as OTLP/HTTP JSON to
Jaeger, Tempo, Langfuse or any OTel collector, with GenAI semantic-convention
attributes. Headers come from `OTEL_EXPORTER_OTLP_HEADERS`. No extra packages.

## Environment

| Variable | Purpose |
|----------|---------|
| `SPLUNK_HEC_URL` | e.g. `https://localhost:8088` |
| `SPLUNK_HEC_TOKEN` | HEC token |
| `AGENTGUARD_BACKEND_URL` | Django API (default `http://localhost:8001`) |

## Demo

```bash
pip install psutil
python demo/run_demo.py --backend-only
python demo/inject_failure.py --backend-only
```

## Publish to PyPI (maintainers)

```bash
cd sdk
python -m build
twine upload dist/*   # requires PYPI token in ~/.pypirc — never commit tokens
```
