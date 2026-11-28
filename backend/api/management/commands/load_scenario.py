"""Load a ground-truth scenario into the database through the real ingest path.

    python manage.py load_scenario tool_timeout [--clear]

Spans are anchored at "now" (event timestamps preserved), so
``AGENTGUARD_STORE=postgres python -m seer investigate`` sees them in its window.
"""
import sys
import time
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from api.agent_models import AgentRun
from api.span_service import upsert_span

REPO = Path(__file__).resolve().parents[4]


class Command(BaseCommand):
    help = "Ingest a fixtures/scenarios/<name>.json scenario via upsert_span."

    def add_arguments(self, parser):
        parser.add_argument("name", nargs="?", help="Scenario name (omit with --list)")
        parser.add_argument("--clear", action="store_true", help="Delete all agent runs first")
        parser.add_argument("--list", action="store_true", help="List scenarios")

    def handle(self, *args, **opts):
        if str(REPO) not in sys.path:
            sys.path.insert(0, str(REPO))
        from tracestore.fixture import list_scenarios, scenario_spans

        if opts["list"] or not opts["name"]:
            for name in list_scenarios():
                self.stdout.write(name)
            return
        try:
            spans = scenario_spans(opts["name"], anchor=time.time())
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        if opts["clear"]:
            deleted, _ = AgentRun.objects.all().delete()
            self.stdout.write(f"Cleared {deleted} rows")
        for span in spans:
            upsert_span(span)
        traces = len({s["trace_id"] for s in spans})
        self.stdout.write(
            self.style.SUCCESS(f"Loaded scenario {opts['name']}: {len(spans)} spans in {traces} traces")
        )
