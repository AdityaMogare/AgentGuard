"""Import agent logs from another system (JSON lines, JSON array or CSV).

    python manage.py import_logs their_logs.jsonl --dry-run          # see how fields map
    python manage.py import_logs their_logs.csv --agent-name billing_agent \\
        --map trace_id=session --map tool_name=step --map status=outcome
    python manage.py import_logs export.json --shift-to-now          # replay old data as recent

Field names are matched automatically where they are common (traceId, run_id,
duration_ms, @timestamp, ...); ``--map ours=theirs`` overrides any of them and
accepts dotted paths for nested fields (``--map error_type=error.type``).
Records go through the same ingest path as the HTTP API. See api/log_import.py.
"""
import json
import math
import sys
import time

from django.core.management.base import BaseCommand, CommandError

from api.agent_models import AgentRun
from api.log_import import ALIASES, convert, read_records
from api.span_service import SpanValidationError, upsert_span


class Command(BaseCommand):
    help = "Convert and ingest agent logs from another system."

    def add_arguments(self, parser):
        parser.add_argument("path", help="Log file, or - for stdin")
        parser.add_argument("--format", default="auto", choices=["auto", "jsonl", "json", "csv"])
        parser.add_argument("--map", action="append", default=[], metavar="OURS=THEIRS",
                            help=f"Map one of our fields to theirs. Ours: {', '.join(ALIASES)}")
        parser.add_argument("--agent-name", default=None, help="Agent name for records that have none")
        parser.add_argument("--shift-to-now", action="store_true",
                            help="Move timestamps so the newest event is now (keeps spacing)")
        parser.add_argument("--dry-run", action="store_true",
                            help="Print the converted span events as JSON lines; write nothing")
        parser.add_argument("--clear", action="store_true", help="Delete all agent runs first")

    def handle(self, *args, **opts):
        mapping = {}
        for item in opts["map"]:
            ours, sep, theirs = item.partition("=")
            if not sep or not ours.strip() or not theirs.strip():
                raise CommandError(f"--map expects OURS=THEIRS, got {item!r}")
            mapping[ours.strip()] = theirs.strip()

        try:
            if opts["path"] == "-":
                text = sys.stdin.read()
            else:
                with open(opts["path"], encoding="utf-8-sig") as fh:
                    text = fh.read()
            records = read_records(text, opts["format"])
            result = convert(records, mapping, opts["agent_name"],
                             shift_to=time.time() if opts["shift_to_now"] else None)
        except (OSError, ValueError) as exc:
            raise CommandError(str(exc)) from exc

        for reason in result.skipped[:20]:
            self.stderr.write(f"skipped {reason}")
        if len(result.skipped) > 20:
            self.stderr.write(f"... and {len(result.skipped) - 20} more skipped")
        if not result.events:
            raise CommandError(f"nothing to import from {len(records)} records")

        if opts["dry_run"]:
            for event in result.events:
                self.stdout.write(json.dumps(event, default=str))
            return

        if opts["clear"]:
            AgentRun.objects.all().delete()
        bad = 0
        for event in result.events:
            try:
                upsert_span(event)
            except (ValueError, SpanValidationError) as exc:
                bad += 1
                self.stderr.write(f"rejected span {event.get('span_id')}: {exc}")

        self._summary(result, len(records), bad)

    def _summary(self, result, n_records, bad):
        events = result.events
        traces = {e["trace_id"] for e in events}
        agents = sorted({e["agent_name"] for e in events})
        failed = sum(e["status"] != "SUCCESS" for e in events if e["span_kind"] != "agent")
        stamps = [e["timestamp"] for e in events if e.get("timestamp") is not None]
        self.stdout.write(self.style.SUCCESS(
            f"Imported {len(events) - bad} spans in {len(traces)} runs from {n_records} records"
            + (f" ({len(result.skipped)} records skipped)" if result.skipped else "")
            + (f" ({bad} rejected)" if bad else "")
        ))
        if result.synthesized_roots:
            self.stdout.write(f"Added a root agent span to {result.synthesized_roots} runs that had none.")
        self.stdout.write(f"Agents: {', '.join(agents)} · failing steps: {failed}")
        if stamps:
            oldest = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(min(stamps)))
            newest = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(max(stamps)))
            minutes = max(60, math.ceil((time.time() - min(stamps)) / 60) + 5)
            self.stdout.write(f"Time range: {oldest} → {newest}")
        else:
            minutes = 60
            self.stdout.write("No timestamps found: spans are dated by import time.")
        self.stdout.write(
            "Investigate (from the repo root, same DATABASE_URL):\n"
            f"  AGENTGUARD_STORE=postgres python -m seer investigate --agent {agents[0]} "
            f"--minutes {minutes} --no-hec --report report.html"
        )
