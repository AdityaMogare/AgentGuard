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

## Run it on logs from another system

Got logs from an agent that isn't instrumented: a CSV, JSON lines or a JSON export? `import_logs` converts and ingests them, so you can investigate data AgentGuard has never seen.

```bash
cd backend
export DATABASE_URL=sqlite:////tmp/their_data.sqlite3     # keep it apart from other data
../venv/bin/python manage.py migrate
../venv/bin/python manage.py import_logs ../fixtures/import_samples/billing_agent.csv --shift-to-now \
    --agent-name billing_agent --map trace_id=session --map span_id=step_no --map tool_name=step \
    --map status=outcome --map timestamp=started_at --map error_type=err
cd ..
AGENTGUARD_STORE=postgres venv/bin/python -m seer investigate --agent billing_agent --no-hec --report report.html
```

- **One record = one step** an agent took. Only a run/trace ID is required. The agent name can come from `--agent-name`.
- **Common field names are picked up automatically** (`traceId`, `run_id`, `duration_ms`, `@timestamp`, `status`, …). Use `--map ours=theirs` for the rest; dotted paths reach nested fields (`--map error_type=error.type`). Ours: `trace_id span_id parent_span_id agent_name span_kind tool_name status error_type latency_ms timestamp attributes input output`.
- **Normalized for you:** IDs that aren't UUIDs, ISO or epoch (s/ms/µs/ns) timestamps, status words, HTTP and OpenTelemetry status codes. Runs with no agent-level record get one added.
- **`--dry-run`** prints the converted spans without writing anything. Check the mapping with it first.
- **Time window:** investigations look back from now (`--minutes`, default 60). Either `--shift-to-now` (moves the newest event to now, keeping the spacing; good for demos), or keep real times and use the `--minutes` value the import prints.
- **What to expect:** failing tools, error types, timeouts and latency regressions, each claim checked against their data. Tracing a failure back to a retrieved document needs `attributes` with the documents and LLM context. No code fix is proposed, because imported logs don't record which code ran.

## Use it over HTTP (any language, no Python)

The backend is a REST API, so anyone can try AgentGuard with `curl`. Start it with `docker compose up --build -d`, or with `cd backend && ../venv/bin/python manage.py migrate && ../venv/bin/python manage.py runserver 8001`. Then:

```bash
# 1. Upload logs (or send steps live from your agent: POST /api/v1/spans/ingest/)
curl -X POST localhost:8001/api/v1/logs/import/ -F file=@fixtures/import_samples/billing_agent.csv \
  -F agent_name=billing_agent -F shift_to_now=true \
  -F map="trace_id=session,span_id=step_no,tool_name=step,status=outcome,timestamp=started_at,error_type=err"

# 2. Investigate: returns root cause, every claim with its check, and the steps taken
curl -X POST localhost:8001/api/v1/investigations/ -H "Content-Type: application/json" -d '{"agent": "billing_agent"}'

# 3. Open the report, or check the record hasn't been altered (run_id from step 2)
open http://localhost:8001/api/v1/investigations/<run_id>/report/
curl localhost:8001/api/v1/investigations/<run_id>/verify/
```

| Endpoint | What it does |
|---|---|
| `POST /api/v1/logs/import/` | Upload a CSV / JSON / JSON-lines file as `file`, or send `{"records": [...]}`. Options: `agent_name`, `map`, `shift_to_now`, `dry_run`, `format`, `clear`. The response says which investigation to run next. |
| `POST /api/v1/spans/ingest/`, `/spans/ingest/batch/` | Send steps live (what the Python SDK does for you) |
| `POST /api/v1/investigations/` | `{"agent": "...", "minutes": 60}`. Runs the investigation and returns the verdict, claims and steps |
| `GET /api/v1/investigations/` | Recent investigations (`?agent=` to filter) |
| `GET /api/v1/investigations/<run_id>/` | One investigation (`?ledger=1` adds the hash-chained ledger) |
| `GET /api/v1/investigations/<run_id>/report/` | The one-page HTML report |
| `GET /api/v1/investigations/<run_id>/verify/` | Integrity check: `{"ok": true, "entries": 8, ...}` |
| `GET /api/v1/agents/` | Agent runs and their steps |

**Access:** `DEBUG=1` is local mode: the API is open until a key exists. `DEBUG=0` is production: every call needs `Authorization: Api-Key …` with the right scope (`spans:write` to send or import, `investigations:run` to investigate, `agents:read` to read), and the server refuses to start without a real `DJANGO_SECRET_KEY`. Set `AGENTGUARD_API_KEY` for a master key, or create scoped keys with `python manage.py create_sdk_key --name tester --scopes spans:write,agents:read,investigations:run`. See **Deploy** below.

Investigations read this backend's database by default; set `AGENTGUARD_STORE=splunk` to investigate Splunk instead. They run synchronously, which takes a few seconds at investigation scale.

## Why AgentGuard (vs Langfuse, LangSmith, Datadog…)

Langfuse, LangSmith and APM tools are good at **recording and showing** agent traces: dashboards, prompt management, datasets, LLM-as-judge evals. Some platforms (Datadog, Galileo and Arize, for example) now also surface automated root-cause insights with supporting evidence, at a scale and with a UI this project doesn't have.

AgentGuard explores a narrower idea: **make the explanation itself checkable.** Every statement in a verdict is a claim that cites one recorded step, code checks each claim against that step, and the whole investigation is kept in a tamper-evident record.

| | Trace and observability platforms | AgentGuard |
|---|---|---|
| Record agent steps | ✅ with a hosted or self-hosted UI | ✅ no trace UI; can export to them over OTLP |
| Root cause | You read the traces; some platforms suggest causes with supporting evidence | Follows the evidence chain: failing tool ← LLM call ← retrieved documents (with versions) |
| Explanation | Free text, insight summaries, or none | A list of claims, each citing one span or query result |
| Is the explanation checked? | LLM-as-judge if configured; we haven't seen per-claim checking documented | Every claim checked against the evidence it cites, by code; the prose can't mention anything the claims don't establish |
| Measured accuracy | Varies by product | On 5 synthetic scenarios written for this repo: 62/62 planted wrong explanations caught, 10/10 correct ones kept, 5/5 root causes right (`make eval`). Not yet measured on production agents |
| Audit trail | Logs | Hash-chained ledger; editing one word is detected (`seer.verify`). Tamper-evident, not tamper-proof: also keep the ledger head somewhere else |
| Fix | Suggested in some products | Targets the code where the failure started, applies it on a branch, re-runs the failure to confirm (5/5 failing → 0/5 in the demo) |
| Needs an LLM or SaaS | Usually | No. Deterministic by default; an LLM (Anthropic or OpenAI) can optionally write the prose and is checked like everything else |

This comparison is our reading of public product descriptions as of November 2026. These products change quickly, so check current docs before relying on it.

**What's different:** explanations as cited, machine-checked claims; root cause traced through retrieval and LLM context, not just the step that threw; a tamper-evident record of the investigation; and fixes proven by re-running the failure.

**Limits, and when to use something else (or alongside):** AgentGuard is a Python-only alpha, instrumented with decorators (no automatic LangChain/LlamaIndex/OpenAI instrumentation yet). It has no trace UI, prompt management or playground. Its root-cause analysis recognizes a fixed set of patterns: failing tools, error and latency spikes, timeouts, and stale or outdated retrieved documents. A wrong answer that raises no error looks like success to it. Investigations run synchronously over a recent window. If you mainly need a trace UI and prompt tooling, use Langfuse or LangSmith and send AgentGuard's spans there over OTLP.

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
- The example `.env` sets `DEBUG=1` (local only). Without a `.env`, the API starts in production mode and asks for a secret key.

## Deploy (so others can use the API)

The Docker image is the deployable unit: it runs gunicorn on port 8001, applies migrations on start, and **defaults to production mode**. Production mode refuses to start on a placeholder secret, requires an API key on every request, and shows no debug pages.

| Variable | Value |
|---|---|
| `DJANGO_SECRET_KEY` | random, at least 32 characters (required) |
| `AGENTGUARD_API_KEY` | random master key, all scopes (or create scoped keys after deploying) |
| `DATABASE_URL` | your Postgres URL (without it, data is lost on redeploy) |
| `SPLUNK_MOCK` | `0` |

Generate random values with `python3 -c "import secrets; print(secrets.token_urlsafe(48))"`. Health check: `GET /api/v1/health/` (shows `"auth_required": true`).

- **Render / Railway / Fly.io:** new web service from this repo using the Dockerfile, port `8001`, a managed Postgres, and the variables above.
- **Your own server:** put the variables in `.env` with `DEBUG=0`, run `docker compose up --build -d`, and put Caddy or nginx in front for HTTPS.
- **Quick demo from your laptop:** the same `.env` with `DEBUG=0`, then `cloudflared tunnel --url http://localhost:8001` (`brew install cloudflared`).

Testers send `-H "Authorization: Api-Key <key>"`. Uploaded logs are stored in your database, so agree with the people sharing data on how long you keep it.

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


