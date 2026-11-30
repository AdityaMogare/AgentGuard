#!/usr/bin/env bash
set -euo pipefail

cd /app/backend

wait_for_db() {
  if [ -z "${DATABASE_URL:-}" ]; then
    return 0
  fi
  echo "Waiting for database..."
  for i in $(seq 1 30); do
    if python -c "
import os, sys
url = os.environ.get('DATABASE_URL', '')
if not url.startswith('postgres'):
    sys.exit(0)
import django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'promptops_backend.settings')
django.setup()
from django.db import connection
connection.ensure_connection()
" 2>/dev/null; then
      echo "Database is ready."
      return 0
    fi
    sleep 2
  done
  echo "Database not ready after 60s" >&2
  exit 1
}

check_settings() {
  # Fail fast with the real reason (e.g. a placeholder secret key in production);
  # wait_for_db hides errors while it retries.
  if ! python -c "
import os, django
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'promptops_backend.settings')
django.setup()
" 2>/tmp/settings_error; then
    echo "AgentGuard API cannot start:" >&2
    tail -n 1 /tmp/settings_error >&2
    exit 1
  fi
}

run_migrate() {
  python manage.py migrate --noinput
}

case "${1:-api}" in
  api)
    # The server is production unless DEBUG=1 is set explicitly (local use).
    export DEBUG="${DEBUG:-0}"
    case "$DEBUG" in
      1|true|True|yes)
        echo "AgentGuard API in LOCAL mode (DEBUG=1): open until an API key exists. Do not expose it publicly." ;;
      *)
        if [ -z "${AGENTGUARD_API_KEY:-}" ]; then
          echo "Production mode: every request needs an API key. Set AGENTGUARD_API_KEY, or create one with:"
          echo "  docker compose exec api python manage.py create_sdk_key --name tester --scopes spans:write,agents:read,investigations:run"
        fi ;;
    esac
    check_settings
    wait_for_db
    run_migrate
    echo "Starting AgentGuard API on :8001"
    exec gunicorn promptops_backend.wsgi:application \
      --bind 0.0.0.0:8001 \
      --workers "${GUNICORN_WORKERS:-2}" \
      --timeout 120 \
      --access-logfile - \
      --error-logfile -
    ;;
  demo)
    wait_for_db
    echo "Running demo (backend=${AGENTGUARD_BACKEND_URL:-http://api:8001})"
    cd /app
    exec python scripts/demo.py "${@:2}"
    ;;
  psutil-demo)
    cd /app
    exec python demo/run_demo.py "${@:2}"
    ;;
  mcp)
    cd /app
    exec python mcp_server/server.py
    ;;
  shell)
    wait_for_db
    run_migrate
    shift
    exec python manage.py "$@"
    ;;
  migrate)
    wait_for_db
    exec python manage.py migrate --noinput
    ;;
  *)
    exec "$@"
    ;;
esac
