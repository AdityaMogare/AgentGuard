# AgentGuard walkthrough

About 10 minutes, from an instrumented AI agent failing to a verified fix, with
every conclusion traced back to the evidence behind it and checked for accuracy.
No Splunk or API keys needed.

## Run it

```bash
python3.11 -m venv venv && source venv/bin/activate
pip install -r requirements.txt && pip install -e sdk/

make demo-step      # pauses between acts — use this when presenting
make demo           # straight through
python scripts/walkthrough.py --open   # also opens the HTML report at the end
```

With Docker only: `docker compose run --rm walkthrough` (acts 1–6; act 7 needs a
git checkout and is skipped inside the image).

Everything lands in `.agentguard/walkthrough/`: the span files, `ledger.jsonl`,
`report.html` and `eval.json`. The walkthrough uses its own SQLite database
there and never touches a database you have configured, unless you pass
`--database-url`. If you do, the agent runs in that database are deleted first.

## What each act shows

| Act | What happens | What to point out |
|---|---|---|
| **1 Healthy baseline** | `demo/agents/rag_agent.py` answers "what's the disk alert threshold?" 20 times (retrieval → LLM → config tool); spans are ingested through the real ingest path (`manage.py ingest_spans`). | One trace per run with four span kinds. Retrieval spans record the ranked documents; LLM spans record which documents were in context (`context_doc_ids`). |
| **2 Inject a failure** | `--fault stale_doc`: the index ranks the archived `kb/disk-policy@v1` (80%) above the current v2 (90%). The LLM answers 80%; `config.apply_threshold` rejects it. | The tool is *where* it fails, not *why*. A naive explanation blames the tool. |
| **3 Governed investigation** | `seer investigate --agent rag_agent` against the database (`AGENTGUARD_STORE=postgres`, no Splunk). | Fixed path: detect → localize → correlate → analyze → audit → remediate → publish. Queries are built by code. The verdict follows the **evidence chain** (failing tool ← LLM call ← retrieval) to the stale document, and is a list of **claims**, each citing one span or query result. |
| **4 Integrity** | `seer.verify` on the ledger, then on a copy with one word changed. | Hash chain: the edited copy fails at the first changed entry (exit 2). The record can't be quietly rewritten. |
| **5 Accuracy** | `seer audit <ledger>` re-runs the auditor from the ledger alone, first on the sealed explanation (9/9 claims supported), then on a plausible wrong one. Then `seer.eval`. | Each claim is checked against the span it cites, and the prose may only mention what the claims establish. The wrong explanation is rejected with the reason spelled out. The eval: **62/62 planted mistakes caught, 10/10 correct explanations kept, 5/5 root causes right** across 5 scenarios and 14 kinds of mistake. |
| **6 Report** | `report.html`: one self-contained page. | Timeline, evidence chain, claims table (click a cite to jump to its span), span tree with documents/prompts, integrity badge, diff. Works offline; easy to attach to an incident. |
| **7 Fix and confirm** | `seer investigate --apply --branch … --verify-fix` in a temporary clone. | The fix targets the **retriever** (`search_kb`), not the tool, because that is where the evidence points. It lands on its own branch, and re-running the failure goes from 5/5 failing to 0/5. |

## Going further

- **Splunk:** send spans with HEC (`SPLUNK_HEC_URL`, `SPLUNK_HEC_TOKEN`) and investigate with `AGENTGUARD_STORE=splunk`; every query is SPL composed in `tracestore/splunk.py`.
- **Claude via MCP:** `python mcp_server/server.py` (telemetry tools) or `python -m seer.mcp_step` (the governed investigation as a single `step()` tool). Ask "why is rag_agent failing?".
- **OpenTelemetry:** `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318` sends the same spans to Jaeger, Langfuse or any OTLP backend (`docker compose --profile otel up -d` starts Jaeger).
- **Your own scenarios:** add one to `fixtures/build_scenarios.py` with its expected root cause; `make eval` will score the pipeline on it.
