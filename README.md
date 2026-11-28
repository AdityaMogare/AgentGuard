# AgentGuard

**Find out *why* your AI agent failed — with an explanation you can check.**

AgentGuard traces every step of a Python agent (retrieval, LLM calls, tools). When runs start failing, it follows the evidence back to the root cause, writes the explanation as claims that each cite a recorded span, checks every claim automatically, and can propose a fix and prove it by re-running the failure. It runs on your own machine or infrastructure: SQLite/Postgres, Splunk, or any OpenTelemetry backend.

Install the SDK from GitHub (not published on PyPI yet):

```bash
pip install "git+https://github.com/AdityaMogare/AgentGuard.git#subdirectory=sdk"
```

## See it in 10 minutes

```bash
git clone https://github.com/AdityaMogare/AgentGuard.git && cd AgentGuard
make setup            # creates ./venv with Python >= 3.10 and installs everything (once)
make demo-step        # guided walkthrough: failure → evidence chain → checked explanation → verified fix
```

Docker only, no Python needed: `docker compose run --rm walkthrough` (acts 1–6).

What each act shows: [WALKTHROUGH.md](WALKTHROUGH.md).

## Use it in your own agent

**1. Decorate the steps of your agent.** One decorator per kind of step; nothing else in your code changes.

```python
import agentguard
from agentguard import trace_agent, trace_llm, trace_retrieval, trace_tool

agentguard.configure(enable_splunk=False)    # send spans to the AgentGuard backend (localhost:8001)

@trace_retrieval("kb.search")                # records the query and ranked documents
def search(query, top_k=3):
    return vector_store.search(query, top_k)  # list of {"doc_id", "version", "score", "text"}

@trace_llm(model="gpt-4o-mini")              # records prompt, completion and which docs were in context
def answer(prompt, context):
    return {"completion": call_your_llm(prompt, context), "finish_reason": "stop"}

@trace_tool("crm.issue_refund")              # records inputs, output, errors, latency
def issue_refund(order_id, days):
    ...

@trace_agent(agent_name="support_agent")     # one trace per run, the other spans nest under it
def handle(question):
    docs = search(question)
    reply = answer(prompt=question, context=docs)
    return issue_refund(...)
```

**2. Start the backend** that stores spans (SQLite by default, Postgres with `DATABASE_URL`), from a clone of this repo:

```bash
make setup
cd backend && ../venv/bin/python manage.py migrate && ../venv/bin/python manage.py runserver 8001
```

**3. Run your agent as usual.** Spans are sent in the background and flushed when the process exits.

**4. Investigate failures** (from the repo root, in another terminal):

```bash
AGENTGUARD_STORE=postgres venv/bin/python -m seer investigate --agent support_agent --no-hec --report report.html
open report.html
```

You get the root cause, every claim with the span it cites and whether it checked out, the evidence chain (tool ← LLM ← retrieval), and a proposed fix when the evidence points at code.

Already using something else? Spans can go to **Splunk** (`SPLUNK_HEC_URL`, `SPLUNK_HEC_TOKEN`, then `AGENTGUARD_STORE=splunk`) or to **Langfuse / Jaeger / Tempo** over OpenTelemetry (`OTEL_EXPORTER_OTLP_ENDPOINT`), at the same time. Claude can query it through the MCP server (`python mcp_server/server.py`).

## Why AgentGuard (vs Langfuse, LangSmith, Datadog…)

Langfuse, LangSmith and APM tools are good at **showing** you traces: dashboards, prompt management, datasets, LLM-as-judge evals. When something breaks, a person still reads the traces and decides what went wrong — or asks an LLM, which will give a confident answer whether or not it is right.

AgentGuard focuses on the step after that: **explaining the failure in a way you can verify.**

| | Trace viewers (Langfuse, LangSmith, APM) | AgentGuard |
|---|---|---|
| Record agent steps | ✅ | ✅ (and can export to them over OTLP) |
| Root cause | You read the traces | Follows the evidence chain: failing tool ← LLM call ← retrieved documents (with versions) |
| Explanation | Free text, or none | A list of claims, each citing one span or query result |
| Is the explanation correct? | LLM-as-judge, if configured | Every claim checked against the evidence it cites, by code, not by another LLM; prose can't mention anything the claims don't establish |
| Measured accuracy | — | 62/62 planted wrong explanations caught, 10/10 correct ones kept, 5/5 root causes right (`make eval`) |
| Audit trail | Logs | Hash-chained ledger; editing one word is detected (`seer.verify`) |
| Fix | — | Targets the code where the failure started, applies it on a branch, re-runs the failure to confirm (5/5 failing → 0/5) |
| Needs an LLM or SaaS | Usually | No. Deterministic by default; an LLM (Anthropic or OpenAI) can optionally write the prose and is checked like everything else |

**What's new:** explanations as cited, machine-checked claims; root cause traced through retrieval and LLM context, not just the step that threw; a tamper-evident record of the investigation; and fixes that are verified, not just suggested.

**When to use something else (or alongside):** AgentGuard is Python-only, alpha, and instrumented with decorators (no automatic LangChain/LlamaIndex/OpenAI instrumentation yet). It has no prompt management, playground or hosted UI. Its root-cause analysis recognizes failing tools, error and latency spikes, timeouts, and stale or outdated retrieved documents. If you mainly need a trace UI and prompt tooling, use Langfuse or LangSmith, and send AgentGuard's spans there over OTLP.

## Architecture

```mermaid
flowchart LR
    A[Your agent<br/>+ AgentGuard SDK] -->|spans| B[(AgentGuard backend<br/>SQLite / Postgres)]
    A -->|HEC| C[(Splunk)]
    A -->|OTLP| D[Langfuse / Jaeger / Tempo]
    B --> E[Seer investigation<br/>detect → localize → correlate →<br/>analyze → audit → remediate]
    C --> E
    E --> F[Report + hash-chained ledger<br/>+ verified fix on a branch]
    B --> G[MCP server<br/>Claude queries telemetry]
    C --> G
```

## Ports (important)

| Service | URL | Purpose |
|---------|-----|---------|
| **Splunk Web** | `http://localhost:8000` | Splunk UI, dashboards, HEC token setup |
| **AgentGuard Django** | `http://localhost:8001` | Span ingest API, alert webhooks |
| **Splunk HEC** | `https://localhost:8088` | SDK sends spans here |
| **Splunk REST** | `https://localhost:8089` | MCP / Claude queries |

Do **not** run Django on port 8000 — that port belongs to Splunk. Splunk URLs like `/en-GB/app/...` will 404 on Django.

## Docker (share with a teammate)

**Prerequisites:** Docker Desktop only.

```bash
cp .env.docker.example .env
docker compose up --build -d
docker compose run --rm demo
```

- API: http://localhost:8001/api/v1/agents/
- Full guide: [DOCKER.md](DOCKER.md)

## Quick start (local Python)

### 1. SDK + demo agents

Requires **Python 3.10+** (3.11 recommended).

```bash
python3.11 -m venv venv && source venv/bin/activate
pip install -r requirements.txt
pip install -e sdk/

cp .env.example .env   # set SPLUNK_HEC_URL + SPLUNK_HEC_TOKEN

python demo/run_demo.py --cycles 3
python demo/inject_failure.py
```

Backend-only (no Splunk):

```bash
AGENTGUARD_BACKEND_URL=http://localhost:8001 python demo/run_demo.py --backend-only
```

### 2. Django backend (optional mirror)

```bash
cd backend
python manage.py makemigrations api   # first time only
python manage.py migrate
python manage.py runserver 8001
# GET http://localhost:8001/api/v1/agents/
# GET http://localhost:8001/api/v1/health/
```

Optional ingest auth:

```bash
# Legacy env key (dev)
export AGENTGUARD_API_KEY=dev-secret

# Or hashed SDK key (production-style)
python manage.py createsuperuser   # once, for JWT
python manage.py create_sdk_key --name ingest
# Use Authorization: Api-Key ag_…
# JWT: POST /api/v1/auth/token/  then manage keys at /api/v1/auth/keys/
```

Async ingest (Celery + Redis):

```bash
export ASYNC_SPAN_INGEST=1 CELERY_TASK_ALWAYS_EAGER=0
celery -A promptops_backend worker -Q spans,metrics,celery -l info
# or: docker compose --profile async up --build -d
```

### 3. Splunk HEC

See [splunk_app/README.md](splunk_app/README.md). Search:

```spl
index=main sourcetype=agentguard:trace status=FAILED
```

### 4. MCP server

```bash
pip install "mcp<2"
SPLUNK_MOCK=1 python mcp_server/server.py
```

Choose where evidence comes from with `AGENTGUARD_STORE` (used by the MCP server **and** seer):

| `AGENTGUARD_STORE` | Reads from | Default when |
|---|---|---|
| `fixture` | ground-truth scenarios in `fixtures/scenarios/` (`AGENTGUARD_SCENARIO`) | `SPLUNK_MOCK=1` |
| `splunk` | Splunk REST (SPL composed in `tracestore/splunk.py`) | `SPLUNK_MOCK=0` |
| `postgres` | spans the Django backend ingested (`DATABASE_URL`; SQLite if unset) | — |

No Splunk at all:

```bash
cd backend && python manage.py load_scenario tool_timeout --clear && cd ..   # or ingest real spans
AGENTGUARD_STORE=postgres python mcp_server/server.py
AGENTGUARD_STORE=postgres python -m seer investigate --no-hec
```

Tools: `search_agent_traces`, `explain_agent_failure`, `agent_health_summary`, `nl_search`, `anomaly_detection`, `failure_rate_analysis`, `alert_summary`, `check_ai_features`

### 5. Seer (governed investigation)

Agent-native closed loop: detect failure spikes in AgentGuard traces, correlate over an exact window, draft + audit a root cause, propose a validated remediation diff, publish the walk to Splunk HEC.

```bash
SPLUNK_MOCK=1 python -m seer investigate --persist --no-hec
python -m seer.verify .agentguard/ledgers/<run_id>.jsonl
python -m seer report .agentguard/ledgers/<run_id>.jsonl -o report.html   # shareable one-page view

# Is the explanation accurate? Auditor + root-cause accuracy over ground-truth scenarios
SPLUNK_MOCK=1 python -m seer.eval

# MCP: driver only sees step()
SPLUNK_MOCK=1 python -m seer.mcp_step
```

Details: [seer/README.md](seer/README.md)

### 6. Hackathon demo (24h sprint)

```bash
chmod +x scripts/setup.sh
./scripts/setup.sh

# Terminal 1
cd backend && python manage.py runserver 8001

# Terminal 2
python scripts/demo.py --traces 150 --backend-only
```

Layers added for demo day:

| Layer | What | Files |
|-------|------|-------|
| Splunk AI Assistant | NL → SPL (rule-based fallback) | `mcp_server/ai_assistant.py` |
| MLTK / anomaly | `DensityFunction` or `anomalydetection` | `splunk_app/mltk_setup.py`, saved searches |
| Smart alerting | Splunk webhooks → Django | `splunk_app/default/alerts.conf`, `sdk/agentguard/alert_handler.py` |

Live Splunk: set `SPLUNK_MOCK=0`, `SPLUNK_HEC_*`, `SPLUNK_REST_TOKEN`, optional `SPLUNK_AI_ASSISTANT_ENABLED=1`.

## Tests

```bash
scripts/test_all.sh        # seer, tracestore, SDK, backend, and the explanation-accuracy eval
```

CI (`.github/workflows/ci.yml`) runs the same script with the backend on Postgres.

## Repo layout

| Path | Purpose |
|------|---------|
| `sdk/agentguard/` | SDK: `@trace_agent`, `@trace_tool`, `@trace_retrieval`, `@trace_llm`, HEC + backend exporters |
| `backend/` | Django + DRF span ingest |
| `demo/` | psutil infrastructure monitors; `demo/agents/rag_agent.py` RAG agent with `--fault stale_doc` |
| `tracestore/` | Evidence stores: fixture scenarios, Splunk (SPL), Postgres (Django ORM) |
| `mcp_server/` | MCP tools + AI Assistant NL→SPL |
| `seer/` | Governed investigation FSM, ledger, correlate, remediate |
| `splunk_app/` | SPL saved searches, alerts, MLTK setup |
| `scripts/` | `setup.sh`, `demo.py` hackathon pipeline |
| `DOCKER.md` | Docker Compose setup for teammates |
| `docker-compose.yml` | API + PostgreSQL + Redis; `--profile demo` (agents), `--profile otel` (Jaeger) |
| `IMPLEMENTATION_PLAN.md` | Full build roadmap |


