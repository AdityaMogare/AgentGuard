"""Phase 7: provider-agnostic LLM config, TLS on by default, honest costs."""
from __future__ import annotations

import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT / "sdk"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

os.environ["SPLUNK_MOCK"] = "1"

from seer import llm  # noqa: E402

CLEAN = {k: "" for k in ("AGENTGUARD_SEER_LLM", "AGENTGUARD_SEER_PROVIDER", "AGENTGUARD_SEER_MODEL",
                          "ANTHROPIC_API_KEY", "OPENAI_API_KEY")}


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._p


class LLMConfigTests(unittest.TestCase):
    def env(self, **kw):
        return mock.patch.dict(os.environ, {**CLEAN, **kw})

    def test_off_by_default(self):
        with self.env(ANTHROPIC_API_KEY="k"):
            self.assertFalse(llm.enabled())
            self.assertIsNone(llm.complete_json("x"))

    def test_provider_selection(self):
        with self.env(AGENTGUARD_SEER_LLM="1", OPENAI_API_KEY="o"):
            self.assertEqual(llm.provider(), "openai")
        with self.env(AGENTGUARD_SEER_LLM="1", OPENAI_API_KEY="o", ANTHROPIC_API_KEY="a"):
            self.assertEqual(llm.provider(), "anthropic")
        with self.env(AGENTGUARD_SEER_LLM="1", AGENTGUARD_SEER_PROVIDER="openai", ANTHROPIC_API_KEY="a"):
            self.assertIsNone(llm.provider())  # asked for openai, no openai key

    def test_model_override(self):
        with self.env(AGENTGUARD_SEER_MODEL="my-model"):
            self.assertEqual(llm.model_for("anthropic"), "my-model")
        with self.env():
            self.assertEqual(llm.model_for("anthropic"), llm.DEFAULT_MODELS["anthropic"])

    def test_anthropic_request_and_fenced_json(self):
        sent = {}

        def fake_post(url, headers=None, json=None, timeout=None):
            sent.update(url=url, headers=headers, body=json)
            return _Resp({"content": [{"type": "text", "text": '```json\n{"ok": true}\n```'}]})

        with self.env(AGENTGUARD_SEER_LLM="1", ANTHROPIC_API_KEY="a"), mock.patch.object(llm.requests, "post", fake_post):
            out = llm.complete_json("check this")
        self.assertEqual(out["ok"], True)
        self.assertTrue(out["model"].startswith("anthropic:"))
        self.assertEqual(sent["url"], "https://api.anthropic.com/v1/messages")
        self.assertEqual(sent["headers"]["x-api-key"], "a")
        self.assertIn("anthropic-version", sent["headers"])
        self.assertEqual(sent["body"]["messages"][0]["content"], "check this")

    def test_failure_returns_none(self):
        def boom(*a, **k):
            raise RuntimeError("network down")

        with self.env(AGENTGUARD_SEER_LLM="1", OPENAI_API_KEY="o"), mock.patch.object(llm.requests, "post", boom):
            self.assertIsNone(llm.complete_json("x"))

    def test_llm_writer_cannot_add_unchecked_facts(self):
        """If an LLM rewrite invents a tool, the claim auditor rejects the analysis."""
        from seer.eval.cases import investigation_context, use_scenario
        from seer.verdict import audit_analysis, write_analysis

        invented = {"root_cause": "Agent 'cpu_monitor' failed because redis.get timed out.",
                    "recommendation": "Restart redis.", "model": "fake"}
        with use_scenario("tool_runtime_error") as sc:
            ctx = investigation_context(sc)
            with mock.patch.object(llm, "enabled", return_value=True), \
                    mock.patch.object(llm, "complete_json", return_value=invented):
                a = write_analysis(ctx)
            self.assertEqual(a["root_cause"], invented["root_cause"])
            audit = audit_analysis(a, evidence=ctx)
        self.assertFalse(audit["ok"])
        self.assertIn("redis.get", audit["notes"])


class TLSDefaultTests(unittest.TestCase):
    def test_splunk_client_verifies_by_default(self):
        from mcp_server import splunk_client

        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SPLUNK_VERIFY_SSL", None)
            self.assertTrue(splunk_client.verify_ssl())
        with mock.patch.dict(os.environ, {"SPLUNK_VERIFY_SSL": "0"}):
            self.assertFalse(splunk_client.verify_ssl())

    def test_hec_exporter_verifies_by_default(self):
        from agentguard.exporters.splunk_hec import SplunkHECExporter

        self.assertTrue(SplunkHECExporter("https://h:8088", "t")._verify_ssl)


class CostTests(unittest.TestCase):
    def test_unknown_model_costs_zero(self):
        from agentguard.utils import calculate_cost

        self.assertEqual(calculate_cost(1000, 1000, "some-new-model"), 0.0)
        self.assertGreater(calculate_cost(1000, 1000, "gpt-4o-mini"), 0.0)
        self.assertEqual(calculate_cost(1000, 1000, None), 0.0)

    def test_pricing_override(self):
        from agentguard.utils import calculate_cost

        with mock.patch.dict(os.environ, {"AGENTGUARD_MODEL_PRICING": '{"house-model": [2, 4]}'}):
            self.assertAlmostEqual(calculate_cost(1_000_000, 500_000, "house-model"), 4.0)


if __name__ == "__main__":
    unittest.main()
