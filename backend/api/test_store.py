"""Phase 2: the Django/Postgres TraceStore answers exactly like the fixture store,
and a full seer investigation over ingested spans reaches the same verdict."""
import os
import sys
import time
from pathlib import Path

from django.test import TestCase

from .span_service import upsert_span

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from tracestore.django_store import DjangoStore  # noqa: E402
from tracestore.fixture import list_scenarios, load_scenario, reset_cache, scenario_spans  # noqa: E402


class _Env:
    def __init__(self, **env):
        self.env = env

    def __enter__(self):
        self.prev = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        reset_cache()

    def __exit__(self, *exc):
        for k, v in self.prev.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        reset_cache()


def _ingest(name, anchor):
    for span in scenario_spans(name, anchor):
        upsert_span(span)


def _strip(rows):
    keys = ("output", "span_kind", "attributes", "code_function", "code_filepath", "input")
    return [{k: v for k, v in r.items() if k not in keys} for r in rows]


class StoreParityTests(TestCase):
    def _parity(self, name):
        anchor = time.time()
        _ingest(name, anchor)
        fx = load_scenario(name, now=anchor)
        db = DjangoStore()
        latest = anchor + 1
        win = {"agent": None, "earliest": latest - 3600, "latest": latest}

        self.assertEqual(db.failure_rates(60), fx.failure_rates(60))
        self.assertEqual(db.health(60), fx.health(60))
        self.assertEqual(db.correlation_rollup(**win), fx.correlation_rollup(**win))
        self.assertEqual(db.error_rollup(**win), fx.error_rollup(**win))
        self.assertEqual(db.anomalies(**win), fx.anomalies(**win))
        tid = fx.spans[-1]["trace_id"]
        self.assertEqual(
            sorted(r["span_id"] for r in db.trace(tid)),
            sorted(r["span_id"] for r in fx.trace(tid)),
        )
        slow_db = _strip(db.slowest(agent=None, minutes=60, limit=5))
        slow_fx = _strip(fx.slowest(agent=None, minutes=60, limit=5))
        self.assertEqual([r["span_id"] for r in slow_db], [r["span_id"] for r in slow_fx])

    def test_parity_every_scenario(self):
        for name in list_scenarios():
            with self.subTest(scenario=name):
                from .agent_models import AgentRun

                AgentRun.objects.all().delete()
                self._parity(name)

    def test_event_time_and_kind_saved(self):
        from .agent_models import Span

        anchor = time.time()
        _ingest("tool_timeout", anchor)
        span = Span.objects.filter(tool_name="psutil.disk_usage").first()
        self.assertIsNotNone(span.event_time)
        self.assertEqual(span.span_kind, "tool")
        self.assertLess(abs(span.event_time.timestamp() - anchor), 3600)


class SeerOverPostgresTests(TestCase):
    """Done-when: seer investigates ingested spans with no Splunk and matches the fixture verdict."""

    def _verdict(self, store, scenario):
        from seer.fsm import InvestigationMachine

        with _Env(AGENTGUARD_STORE=store, AGENTGUARD_SCENARIO=scenario, SPLUNK_MOCK="1"):
            result = InvestigationMachine().run_to_completion(
                minutes=60, remediate=False, publish_hec=False
            )
        v = result["verdict"] or {}
        claims = {(c.get("field") or c["type"]): c.get("value") for c in v.get("claims") or []}
        return v.get("status"), claims, v.get("auditor_ok")

    def test_same_verdict_as_fixture(self):
        from .agent_models import AgentRun

        for name in list_scenarios():
            with self.subTest(scenario=name):
                AgentRun.objects.all().delete()
                _ingest(name, time.time())
                pg = self._verdict("postgres", name)
                fx = self._verdict("fixture", name)
                self.assertEqual(pg[0], load_scenario(name, now=time.time()).expected["verdict"])
                self.assertEqual(pg[0], fx[0])
                self.assertEqual(pg[1], fx[1])
                if pg[0] != "CLEAR":
                    self.assertTrue(pg[2])


class IngestSpansCommandTests(TestCase):
    def test_ingest_jsonl(self):
        import json
        import tempfile
        from io import StringIO

        from django.core.management import call_command

        from .agent_models import Span

        spans = scenario_spans("rag_stale_doc", time.time())
        with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as fh:
            fh.write("not json\n")
            for s in spans:
                fh.write(json.dumps(s) + "\n")
        out = StringIO()
        call_command("ingest_spans", fh.name, "--clear", stdout=out)
        self.assertIn(f"Ingested {len(spans)} spans", out.getvalue())
        llm = Span.objects.filter(span_kind="llm").first()
        self.assertEqual(llm.attributes["context_doc_ids"][0][:14], "kb/disk-policy")
        self.assertTrue(Span.objects.filter(code_function="demo.agents.rag_agent:search_kb").exists())
