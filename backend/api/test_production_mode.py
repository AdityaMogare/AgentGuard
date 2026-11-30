"""DEBUG=0 is production: a real secret key and credentials on every request."""
import os
import subprocess
import sys
import uuid
from pathlib import Path
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings
from rest_framework.test import APIClient

from api.auth_models import SDKApiKey
from api.auth_utils import generate_sdk_key

BACKEND = Path(__file__).resolve().parents[1]


def _span():
    t = str(uuid.uuid4())
    return {"trace_id": t, "span_id": t, "agent_name": "a", "status": "SUCCESS", "span_kind": "agent"}


class SecretKeyGuardTests(SimpleTestCase):
    def _check(self, **env):
        base = {k: v for k, v in os.environ.items() if k not in ("DEBUG", "DJANGO_SECRET_KEY")}
        return subprocess.run(
            [sys.executable, "manage.py", "check"], cwd=BACKEND, env={**base, **env},
            capture_output=True, text=True, timeout=60,
        )

    def test_production_refuses_missing_or_placeholder_secret(self):
        for secret in (None, "change-me-in-production", "change-me-for-shared-deployments", "short"):
            env = {"DEBUG": "0"} if secret is None else {"DEBUG": "0", "DJANGO_SECRET_KEY": secret}
            proc = self._check(**env)
            self.assertNotEqual(proc.returncode, 0, secret)
            self.assertIn("DJANGO_SECRET_KEY", proc.stderr)

    def test_production_starts_with_real_secret_and_local_mode_needs_none(self):
        self.assertEqual(self._check(DEBUG="0", DJANGO_SECRET_KEY="x" * 48).returncode, 0)
        self.assertEqual(self._check(DEBUG="1").returncode, 0)


class ProductionAuthTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        env = {k: v for k, v in os.environ.items() if k not in ("AGENTGUARD_API_KEY", "AGENTGUARD_LEGACY_API_KEY")}
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    @override_settings(AGENTGUARD_LOCAL_MODE=False)
    def test_production_requires_credentials_even_with_no_keys(self):
        self.assertFalse(SDKApiKey.objects.exists())
        for method, url, body in [
            ("post", "/api/v1/spans/ingest/", _span()),
            ("get", "/api/v1/agents/", None),
            ("post", "/api/v1/investigations/", {}),
            ("get", "/api/v1/investigations/", None),
            ("post", "/api/v1/logs/import/", {"records": [{"run_id": "r", "agent": "a"}]}),
            ("get", "/api/v1/prompts/", None),  # legacy PromptOps endpoint
        ]:
            r = getattr(self.client, method)(url, body, format="json")
            self.assertIn(r.status_code, (401, 403), (method, url, r.status_code))
        health = self.client.get("/api/v1/health/").json()
        self.assertTrue(health["auth_required"])

    @override_settings(AGENTGUARD_LOCAL_MODE=False)
    def test_production_accepts_env_key_and_scoped_keys(self):
        with mock.patch.dict(os.environ, {"AGENTGUARD_API_KEY": "master-" + "k" * 40}):
            self.client.credentials(HTTP_AUTHORIZATION="Api-Key master-" + "k" * 40)
            self.assertEqual(self.client.post("/api/v1/spans/ingest/", _span(), format="json").status_code, 201)
            self.assertEqual(self.client.get("/api/v1/prompts/").status_code, 200)
        plain, prefix, hashed = generate_sdk_key()
        SDKApiKey.objects.create(name="t", key_prefix=prefix, key_hash=hashed, scopes=["agents:read"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Api-Key {plain}")
        self.assertEqual(self.client.get("/api/v1/agents/").status_code, 200)
        self.assertEqual(self.client.post("/api/v1/spans/ingest/", _span(), format="json").status_code, 403)

    @override_settings(AGENTGUARD_LOCAL_MODE=True)
    def test_local_mode_is_open_until_a_key_exists(self):
        self.assertEqual(self.client.post("/api/v1/spans/ingest/", _span(), format="json").status_code, 201)
        self.assertEqual(self.client.get("/api/v1/prompts/").status_code, 200)
        self.assertFalse(self.client.get("/api/v1/health/").json()["auth_required"])
        _, prefix, hashed = generate_sdk_key()
        SDKApiKey.objects.create(name="t", key_prefix=prefix, key_hash=hashed, scopes=["*"])
        self.assertIn(self.client.post("/api/v1/spans/ingest/", _span(), format="json").status_code, (401, 403))
        self.assertTrue(self.client.get("/api/v1/health/").json()["auth_required"])
