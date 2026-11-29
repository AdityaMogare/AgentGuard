"""The investigation and log-import HTTP API, end to end over the test database."""
import os
from pathlib import Path
from unittest import mock

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from api.agent_models import Investigation, Span
from api.auth_models import SDKApiKey
from api.auth_utils import generate_sdk_key

SAMPLE = Path(__file__).resolve().parents[2] / "fixtures" / "import_samples" / "billing_agent.csv"
MAP = "trace_id=session,span_id=step_no,tool_name=step,status=outcome,timestamp=started_at,error_type=err"


def _key(scopes):
    plain, prefix, hashed = generate_sdk_key()
    SDKApiKey.objects.create(name="t", key_prefix=prefix, key_hash=hashed, scopes=scopes)
    return plain


class InvestigationApiTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        env = {k: v for k, v in os.environ.items() if k not in ("AGENTGUARD_STORE", "AGENTGUARD_API_KEY")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _import(self, **extra):
        upload = SimpleUploadedFile("billing.csv", SAMPLE.read_bytes(), content_type="text/csv")
        data = {"file": upload, "agent_name": "billing_agent", "map": MAP, "shift_to_now": "true", **extra}
        return self.client.post("/api/v1/logs/import/", data, format="multipart")

    def test_import_investigate_report_verify(self):
        r = self._import()
        self.assertEqual(r.status_code, 201, r.content)
        body = r.json()
        self.assertEqual((body["records"], body["spans"], body["runs"]), (80, 120, 40))
        self.assertEqual(body["failing_steps"], 10)
        self.assertEqual(body["next"]["body"]["agent"], "billing_agent")

        r = self.client.post("/api/v1/investigations/", body["next"]["body"], format="json")
        self.assertEqual(r.status_code, 201, r.content)
        inv = r.json()
        self.assertEqual(inv["state"], "DONE")
        self.assertEqual(inv["status"], "REGRESSION")
        self.assertIn("payments.charge_card", inv["root_cause"])
        self.assertIn("TimeoutError", inv["root_cause"])
        claims = inv["verdict"]["claims"]
        self.assertTrue(claims)
        self.assertTrue(all(c["result"] == "supported" for c in claims))
        self.assertNotIn("AGENTGUARD_STORE", os.environ)  # store setting doesn't leak out of the run

        run = inv["run_id"]
        detail = self.client.get(f"/api/v1/investigations/{run}/").json()
        self.assertEqual(detail["root_cause"], inv["root_cause"])
        self.assertNotIn("ledger", detail)
        self.assertTrue(self.client.get(f"/api/v1/investigations/{run}/?ledger=1").json()["ledger"])

        report = self.client.get(f"/api/v1/investigations/{run}/report/")
        self.assertEqual(report.status_code, 200)
        self.assertEqual(report["Content-Type"], "text/html; charset=utf-8")
        self.assertIn(b"Ledger verified", report.content)

        verify = self.client.get(f"/api/v1/investigations/{run}/verify/").json()
        self.assertTrue(verify["ok"])
        self.assertGreater(verify["entries"], 3)

        listing = self.client.get("/api/v1/investigations/?agent=billing_agent").json()["results"]
        self.assertEqual([i["run_id"] for i in listing], [run])

    def test_tampered_ledger_fails_verification(self):
        self._import()
        run = self.client.post("/api/v1/investigations/", {"agent": "billing_agent"}, format="json").json()["run_id"]
        inv = Investigation.objects.get(run_id=run)
        inv.ledger[1]["detail"] = str(inv.ledger[1].get("detail", "")) + " (edited)"
        inv.save()
        verify = self.client.get(f"/api/v1/investigations/{run}/verify/").json()
        self.assertFalse(verify["ok"])
        self.assertTrue(verify["errors"])

    def test_clear_when_nothing_failed(self):
        r = self.client.post("/api/v1/investigations/", {"agent": "nobody"}, format="json")
        self.assertEqual(r.status_code, 201)
        self.assertEqual(r.json()["status"], "CLEAR")

    def test_import_json_records_and_dry_run(self):
        records = [{"run_id": "r1", "agent": "bot", "tool": "x", "status": "error"}]
        r = self.client.post("/api/v1/logs/import/", {"records": records, "dry_run": True}, format="json")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertTrue(r.json()["dry_run"])
        self.assertEqual(len(r.json()["events"]), 2)  # step + synthesized root
        self.assertEqual(Span.objects.count(), 0)

    def test_bad_requests(self):
        cases = [
            ("/api/v1/investigations/", {"minutes": "lots"}, "json"),
            ("/api/v1/investigations/", {"minutes": 0}, "json"),
            ("/api/v1/investigations/", {"agent": ["a"]}, "json"),
            ("/api/v1/logs/import/", {}, "json"),
            ("/api/v1/logs/import/", {"records": [{"foo": 1}]}, "json"),
            ("/api/v1/logs/import/", {"records": [{"run_id": "r"}], "map": "nonsense"}, "json"),
        ]
        for url, data, fmt in cases:
            r = self.client.post(url, data, format=fmt)
            self.assertEqual(r.status_code, 400, (url, data, r.content))
        self.assertEqual(self.client.get("/api/v1/investigations/00000000-0000-0000-0000-000000000000/").status_code, 404)

    def test_keys_and_scopes_are_enforced(self):
        read_only = _key(["agents:read"])
        anon = self.client.post("/api/v1/investigations/", {}, format="json")
        self.assertIn(anon.status_code, (401, 403))
        self.client.credentials(HTTP_AUTHORIZATION=f"Api-Key {read_only}")
        self.assertEqual(self.client.get("/api/v1/investigations/").status_code, 200)
        self.assertEqual(self.client.post("/api/v1/investigations/", {}, format="json").status_code, 403)
        self.assertEqual(self._import().status_code, 403)
        runner = _key(["investigations:run", "spans:write"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Api-Key {runner}")
        self.assertEqual(self._import().status_code, 201)
        self.assertEqual(self.client.post("/api/v1/investigations/", {}, format="json").status_code, 201)
