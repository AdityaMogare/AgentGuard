"""Ingest span events (JSON lines, as printed by an exporter / ``--stdout``)
through the same path as the HTTP API.

    python demo/agents/rag_agent.py --fault stale_doc --runs 20 --stdout > spans.jsonl
    python manage.py ingest_spans spans.jsonl [--clear]
    ... | python manage.py ingest_spans -
"""
import json
import sys

from django.core.management.base import BaseCommand, CommandError

from api.agent_models import AgentRun
from api.span_service import SpanValidationError, upsert_span


class Command(BaseCommand):
    help = "Ingest JSON-lines span events via upsert_span."

    def add_arguments(self, parser):
        parser.add_argument("path", help="JSONL file, or - for stdin")
        parser.add_argument("--clear", action="store_true", help="Delete all agent runs first")

    def handle(self, *args, **opts):
        if opts["clear"]:
            AgentRun.objects.all().delete()
        stream = sys.stdin if opts["path"] == "-" else open(opts["path"], encoding="utf-8")
        n = bad = 0
        traces = set()
        try:
            for line in stream:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    event = json.loads(line)
                    upsert_span(event)
                    n += 1
                    traces.add(event.get("trace_id"))
                except (ValueError, SpanValidationError) as exc:
                    bad += 1
                    self.stderr.write(f"skipped: {exc}")
        finally:
            if stream is not sys.stdin:
                stream.close()
        if n == 0 and bad:
            raise CommandError("no spans ingested")
        self.stdout.write(self.style.SUCCESS(f"Ingested {n} spans in {len(traces)} traces" + (f" ({bad} skipped)" if bad else "")))
