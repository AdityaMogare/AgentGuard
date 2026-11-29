"""Importing logs from another system: field mapping, normalization, ingest."""
import io
import json
import os
import tempfile
import time
import uuid

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase

from api.agent_models import AgentRun, Span
from api.log_import import (
    as_uuid,
    convert,
    normalize_status,
    parse_timestamp,
    read_records,
)

CSV = (
    "session,step,outcome,duration_ms,started_at,err\n"
    "s1,crm.lookup,ok,20,2026-01-01T10:00:00Z,\n"
    "s1,payments.charge,timeout,30000,2026-01-01T10:00:01Z,gateway did not respond\n"
    "s2,crm.lookup,ok,25,2026-01-01T10:01:00Z,\n"
    "s2,payments.charge,error,200,2026-01-01T10:01:01Z,ValueError: card declined\n"
)
MAP = {"trace_id": "session", "tool_name": "step", "status": "outcome", "timestamp": "started_at", "error_type": "err"}


class NormalizeTests(SimpleTestCase):
    def test_status_words_codes_and_booleans(self):
        cases = {
            "ok": "SUCCESS", "Success": "SUCCESS", "STATUS_CODE_ERROR": "FAILED", "error": "FAILED",
            "timed out": "TIMEOUT", "deadline-exceeded": "TIMEOUT", True: "SUCCESS", False: "FAILED",
            200: "SUCCESS", "500": "FAILED", 504: "TIMEOUT", 2: "FAILED", 1: "SUCCESS",
        }
        for raw, want in cases.items():
            self.assertEqual(normalize_status(raw), want, raw)
        self.assertEqual(normalize_status(None, has_error=True), "FAILED")
        self.assertEqual(normalize_status("weird", has_error=False), "SUCCESS")

    def test_timestamps(self):
        want = 1767261600.0  # 2026-01-01T10:00:00Z
        for raw in ("2026-01-01T10:00:00Z", "2026-01-01T10:00:00+00:00", "2026-01-01T10:00:00",
                    want, str(int(want)), want * 1e3, want * 1e6, want * 1e9):
            self.assertAlmostEqual(parse_timestamp(raw), want, places=3, msg=raw)
        self.assertIsNone(parse_timestamp(""))
        with self.assertRaises(ValueError):
            parse_timestamp("last tuesday")

    def test_ids_are_stable(self):
        real = str(uuid.uuid4())
        self.assertEqual(str(as_uuid(real, "span")), real)
        self.assertEqual(as_uuid("run-42", "trace"), as_uuid("run-42", "trace"))
        self.assertNotEqual(as_uuid("run-42", "trace"), as_uuid("run-43", "trace"))


class ConvertTests(SimpleTestCase):
    def test_csv_with_mapping(self):
        res = convert(read_records(CSV), MAP, default_agent="billing")
        self.assertEqual(res.skipped, [])
        self.assertEqual(res.synthesized_roots, 2)
        tools = [e for e in res.events if e["span_kind"] == "tool"]
        roots = [e for e in res.events if e["span_kind"] == "agent"]
        self.assertEqual(len(tools), 4)
        timeout, declined = tools[1], tools[3]
        self.assertEqual((timeout["status"], timeout["error_type"]), ("TIMEOUT", "TimeoutError"))
        self.assertEqual(timeout["output"], "gateway did not respond")  # message kept, not used as type
        self.assertEqual((declined["status"], declined["error_type"]), ("FAILED", "ValueError"))
        self.assertEqual(tools[0]["error_type"], None)
        # every step hangs off its run's synthesized root, which reflects the failure
        root_ids = {r["span_id"] for r in roots}
        self.assertTrue(all(t["parent_span_id"] in root_ids for t in tools))
        self.assertTrue(all(r["status"] == "FAILED" for r in roots))

    def test_aliases_need_no_mapping(self):
        recs = [{"traceId": "t1", "spanId": "a", "agent": "bot", "kind": "retriever", "name": "kb.search",
                 "status": "ok", "durationMs": 12, "@timestamp": 1767261600000}]
        (step, root) = convert(recs).events
        self.assertEqual((step["span_kind"], step["tool_name"], step["agent_name"]), ("retrieval", "kb.search", "bot"))
        self.assertEqual(step["timestamp"], 1767261600.0)
        self.assertEqual(step["latency_ms"], 12.0)
        self.assertEqual(root["span_kind"], "agent")

    def test_nested_fields_and_existing_root(self):
        recs = [
            {"run": "r1", "id": "root", "agent": "bot", "type": "chain", "status": "error"},
            {"run": "r1", "id": "c", "parent": "root", "agent": "bot", "tool": "x", "error": {"type": "KeyError"}},
        ]
        res = convert(recs, {"trace_id": "run"})
        self.assertEqual(res.synthesized_roots, 0)
        root, child = res.events
        self.assertEqual(child["parent_span_id"], root["span_id"])
        self.assertEqual((child["status"], child["error_type"]), ("FAILED", "KeyError"))

    def test_unconvertible_records_are_reported(self):
        res = convert([{"agent": "bot"}, {"trace_id": "t"}, {"trace_id": "t", "agent": "bot", "latency_ms": "slow"}])
        self.assertEqual(res.events, [])
        self.assertEqual(len(res.skipped), 3)
        self.assertIn("trace", res.skipped[0])
        self.assertIn("agent name", res.skipped[1])
        self.assertIn("latency_ms", res.skipped[2])

    def test_unknown_mapping_target(self):
        with self.assertRaises(ValueError):
            convert([], {"colour": "x"})

    def test_shift_to_now_keeps_spacing(self):
        res = convert(read_records(CSV), MAP, default_agent="billing", shift_to=2_000_000_000.0)
        stamps = sorted(e["timestamp"] for e in res.events)
        self.assertEqual(stamps[-1], 2_000_000_000.0)
        self.assertEqual(stamps[-1] - stamps[0], 61.0)

    def test_formats(self):
        rows = [{"trace_id": "t", "agent": "a"}]
        self.assertEqual(read_records(json.dumps(rows)), rows)
        self.assertEqual(read_records(json.dumps({"spans": rows})), rows)
        self.assertEqual(read_records("\n".join(json.dumps(r) for r in rows * 2)), rows * 2)
        self.assertEqual(read_records(json.dumps(rows[0])), rows)


class ImportCommandTests(TestCase):
    def _file(self, text, suffix):
        fh = tempfile.NamedTemporaryFile("w", suffix=suffix, delete=False)
        fh.write(text)
        fh.close()
        self.addCleanup(os.unlink, fh.name)
        return fh.name

    def _args(self):
        out = []
        for ours, theirs in MAP.items():
            out += ["--map", f"{ours}={theirs}"]
        return out

    def test_imports_and_prints_investigate_command(self):
        path = self._file(CSV, ".csv")
        out = io.StringIO()
        call_command("import_logs", path, "--agent-name", "billing", *self._args(), stdout=out)
        self.assertEqual(Span.objects.count(), 6)
        self.assertEqual(AgentRun.objects.filter(status="FAILED").count(), 2)
        self.assertEqual(Span.objects.filter(status="TIMEOUT").count(), 1)
        self.assertIsNotNone(Span.objects.filter(tool_name="crm.lookup").first().event_time)
        text = out.getvalue()
        self.assertIn("Imported 6 spans in 2 runs from 4 records", text)
        self.assertIn("seer investigate --agent billing --minutes", text)

    def test_shift_to_now_dates_recently(self):
        path = self._file(CSV, ".csv")
        call_command("import_logs", path, "--agent-name", "billing", "--shift-to-now", *self._args(), stdout=io.StringIO())
        newest = max(s.event_time.timestamp() for s in Span.objects.all())
        self.assertLess(abs(newest - time.time()), 60)

    def test_dry_run_writes_nothing(self):
        path = self._file(CSV, ".csv")
        out = io.StringIO()
        call_command("import_logs", path, "--agent-name", "billing", "--dry-run", *self._args(), stdout=out)
        self.assertEqual(Span.objects.count(), 0)
        self.assertEqual(len(out.getvalue().strip().splitlines()), 6)

    def test_nothing_importable_is_an_error(self):
        path = self._file('{"foo": 1}\n{"bar": 2}\n', ".jsonl")
        with self.assertRaises(CommandError):
            call_command("import_logs", path, stdout=io.StringIO(), stderr=io.StringIO())

    def test_bad_map_argument(self):
        path = self._file(CSV, ".csv")
        with self.assertRaises(CommandError):
            call_command("import_logs", path, "--map", "trace_id", stdout=io.StringIO())
