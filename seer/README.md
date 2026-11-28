# AgentGuard Seer

Governed agent-native investigation loop (kassi-style) on top of AgentGuard telemetry.

**Failure spike → localize → correlate → analyze → audit → remediate → publish**

The driving agent sees one tool, `step(action, inputs)`. Illegal moves are refused. Every step and refusal is hash-chained; `python -m seer.verify` proves the trail.

## Quick start (mock Splunk)

```bash
# Full autonomous walk
SPLUNK_MOCK=1 python -m seer investigate --persist --no-hec

# One-page HTML report (offline: steps, span tree, evidence chain, claims, diff)
SPLUNK_MOCK=1 python -m seer investigate --scenario rag_stale_doc --no-hec --report report.html
python -m seer report .agentguard/ledgers/<run_id>.jsonl -o report.html

# Verify the ledger
python -m seer.verify .agentguard/ledgers/<run_id>.jsonl

# Governed MCP server (single step tool + status + run_investigation)
SPLUNK_MOCK=1 python -m seer.mcp_step
```

Live Splunk: set `SPLUNK_MOCK=0`, `SPLUNK_HEC_*`, `SPLUNK_REST_TOKEN` (omit `--no-hec` to publish the walk as `sourcetype=agentguard:seer`).

Without Splunk: `AGENTGUARD_STORE=postgres python -m seer investigate --no-hec` reads spans the Django backend ingested (load a scenario with `python manage.py load_scenario <name>`). Every step records which store answered and the exact query (SPL, ORM or fixture) in the ledger.

## Ground-truth scenarios (mock mode)

With `SPLUNK_MOCK=1`, every mock code path (detect, localize, correlate, anomaly detection, MCP tools) reads one scenario from `fixtures/scenarios/`, so all steps agree. Each scenario carries the true root cause in `expected`.

```bash
python -m seer scenarios                                   # list scenarios + expected verdicts
SPLUNK_MOCK=1 python -m seer investigate --scenario tool_timeout --no-hec
python fixtures/build_scenarios.py                         # regenerate after editing
```

| Scenario | Expected |
|----------|----------|
| `tool_runtime_error` (default) | REGRESSION — `cpu_monitor` / `psutil.cpu_percent` / RuntimeError |
| `tool_timeout` | REGRESSION — `disk_monitor` / `psutil.disk_usage` / TimeoutError |
| `rag_stale_doc` | REGRESSION — `rag_agent` / `config.apply_threshold` / ValueError, **caused by** stale `kb/disk-policy@v1` from `kb.search` |
| `latency_degradation` | DEGRADING — `memory_monitor` / `psutil.virtual_memory` |
| `healthy` | CLEAR |

## Legal path

| Action | From | To |
|--------|------|-----|
| `detect` | START | DETECTED (or DONE if clear) |
| `localize` | DETECTED | LOCALIZED |
| `correlate` | LOCALIZED | CORRELATED |
| `analyze` | CORRELATED | ANALYZED |
| `audit` | ANALYZED | AUDITED |
| `remediate` | AUDITED | REMEDIATED |
| `publish` | AUDITED / REMEDIATED | PUBLISHED |
| `finish` | PUBLISHED | DONE |
| `clear` | several | DONE |

## How explanations are checked

The writer emits **structured claims**, each with one citation, and renders the prose from them:

```json
{"type": "tool",  "value": "psutil.cpu_percent", "cite": "span:ad527105d0799b37"}
{"type": "count", "field": "error_count", "value": 6, "cite": "spl:error_rollup"}
```

The auditor (`seer/claims.py`) resolves each cite against evidence the run actually collected (spans, traces, the correlation / error-rollup / anomaly result sets) and marks the claim `supported`, `contradicted`, `unresolved` (cite points at nothing collected) or `uncited`. It also checks the prose: any agent, tool, error type, trace ID or counted number it mentions must be backed by a claim. One non-supported claim or unbacked mention fails the audit.

### Evidence chain

When the failing span has LLM / retrieval siblings, localize walks back from it (`seer/chain.py`): failing tool ← LLM call (its `context_doc_ids`) ← retrieval (ranked documents). If the LLM used a document version while the same retrieval returned a newer version lower down, the verdict says so and cites both spans; the auditor checks `llm_context` / `retrieved_doc` claims against span attributes and rejects an explanation that blames only the tool when the chain shows the upstream cause.

### Measuring it

```bash
SPLUNK_MOCK=1 python -m seer.eval
```

For every scenario it builds the correct explanation, a faithful paraphrase, and 12 deliberately wrong versions (wrong agent / error / tool, inflated count, made-up trace, missing cite, invented extra entity, prose that contradicts correct claims, wrong status, prose-only, and the fabricated root cause from the original review). It also runs the full pipeline and compares the verdict to the scenario's ground truth. It reports how many wrong explanations were caught, how many correct ones were kept, and how many root causes were right, writes `.agentguard/eval/report.json`, and exits 1 on any miss.

Current result: 62/62 wrong caught, 10/10 correct kept, 5/5 root causes right (including the stale-document cause). The Phase 0 auditor caught 8/48.

## Design notes

- **Queries are never model-authored** — `tracestore/` builds them (SPL in `tracestore/splunk.py`) from wall-clock epochs; the fixture and Postgres stores share one aggregation core (`tracestore/rows.py`), so they give identical answers.
- **Verdict hint is deterministic** from correlation numbers; the writer only narrates; an independent auditor checks every claim against the evidence it cites (below).
- **Remediation targets the code that failed** (`seer/fixes.py`): the failing span's `code_function`/`code_filepath` (or, for a stale document, the retrieval function). Fixes are a helper added after the imports plus a decorator placed directly above `def` (AST-located, re-parsed, rendered as a diff; `dry_run=True` by default): bounded retry for transient errors, latest-version-only retrieval for stale documents, a latency-budget warning for slowdowns. Validation errors get no code edit — the tool was right to reject the input.
- **`--apply [--branch NAME] [--verify-fix]`** commits the fix on a new branch through a temporary git worktree (your checkout is never touched). `--verify-fix` re-runs a reproduction harness on HEAD and on the branch and reports failures before/after; it exists for the demo RAG agent and is reported as skipped elsewhere.
- Optional LLM enrichment: `AGENTGUARD_SEER_LLM=1` + `ANTHROPIC_API_KEY` or `OPENAI_API_KEY` (`AGENTGUARD_SEER_PROVIDER`, `AGENTGUARD_SEER_MODEL` to choose; defaults in `seer/llm.py`). The claim auditor checks whatever the model writes.

## Tests

```bash
SPLUNK_MOCK=1 python -m unittest seer.test_seer seer.test_fixtures seer.test_claims -v
```
