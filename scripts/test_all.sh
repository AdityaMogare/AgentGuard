#!/usr/bin/env bash
# Run every AgentGuard test suite + the explanation-accuracy eval.
#   scripts/test_all.sh                 # uses `python`
#   PYTHON=venv/bin/python scripts/test_all.sh
# Backend tests use DATABASE_URL when set (CI runs them on Postgres), else SQLite.
set -euo pipefail
cd "$(dirname "$0")/.."
PY="${PYTHON:-python}"
export SPLUNK_MOCK=1
unset AGENTGUARD_STORE AGENTGUARD_SCENARIO

echo "== seer + tracestore"
"$PY" -m unittest discover -t . -s seer -p 'test_*.py'
"$PY" -m unittest discover -t . -s tracestore -p 'test_*.py'

echo "== sdk"
(cd sdk && "$PY" -m unittest test_tracer test_otlp)

echo "== backend"
(cd backend && "$PY" manage.py test api)

echo "== explanation accuracy eval"
"$PY" -m seer.eval --out .agentguard/eval/report.json
