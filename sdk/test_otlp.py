"""OTLP/HTTP JSON export, checked against a local receiver."""
from __future__ import annotations

import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

import agentguard  # noqa: E402
from agentguard.exporters.otlp import OTLPExporter, _hex_id, resolve_endpoint, to_otlp_span  # noqa: E402


class _Receiver(BaseHTTPRequestHandler):
    bodies: list = []

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length", 0))
        _Receiver.bodies.append((self.path, dict(self.headers), json.loads(self.rfile.read(length))))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


class OTLPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), _Receiver)
        cls.url = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        agentguard.configure(enable_splunk=False, enable_backend=False, enable_otlp=False)

    def setUp(self):
        _Receiver.bodies.clear()

    def test_ids(self):
        tid = "2525ea9d-5d85-4328-9ec7-0eda6c1c33d7"
        self.assertEqual(_hex_id(tid, 16), tid.replace("-", ""))
        self.assertEqual(len(_hex_id(tid, 8)), 16)
        self.assertEqual(_hex_id(None, 8), "")

    def test_endpoint_resolution(self):
        with mock.patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://x:4318/"}, clear=False):
            os.environ.pop("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", None)
            self.assertEqual(resolve_endpoint(), "http://x:4318/v1/traces")
        self.assertEqual(resolve_endpoint("http://y:4318"), "http://y:4318/v1/traces")
        self.assertEqual(resolve_endpoint("http://y/api/public/otel/v1/traces"), "http://y/api/public/otel/v1/traces")

    def test_rag_agent_exports_a_connected_genai_trace(self):
        from demo.agents import rag_agent

        with mock.patch.dict(os.environ, {"OTEL_EXPORTER_OTLP_HEADERS": "Authorization=Basic%20abc"}):
            client = agentguard.configure(enable_splunk=False, enable_backend=False, otlp_endpoint=self.url)
        rag_agent.FAULT = "stale_doc"
        try:
            rag_agent.rag_cycle()
        except ValueError:
            pass
        finally:
            rag_agent.FAULT = "none"
        client.queue.join()
        client.stop_worker()

        self.assertEqual(len(_Receiver.bodies), 1)
        path, headers, body = _Receiver.bodies[0]
        self.assertEqual(path, "/v1/traces")
        self.assertEqual(headers.get("Authorization"), "Basic abc")
        rs = body["resourceSpans"][0]
        svc = {a["key"]: a["value"] for a in rs["resource"]["attributes"]}
        self.assertEqual(svc["service.name"]["stringValue"], "agentguard")
        spans = rs["scopeSpans"][0]["spans"]
        self.assertEqual(len(spans), 4)
        self.assertEqual(len({s["traceId"] for s in spans}), 1)
        self.assertEqual(len(spans[0]["traceId"]), 32)
        root = next(s for s in spans if "parentSpanId" not in s)
        children = [s for s in spans if s is not root]
        self.assertTrue(all(c["parentSpanId"] == root["spanId"] for c in children))

        def attrs(s):
            return {a["key"]: next(iter(a["value"].values())) for a in s["attributes"]}

        by_op = {attrs(s)["gen_ai.operation.name"]: s for s in spans}
        self.assertEqual(set(by_op), {"invoke_agent", "retrieval", "chat", "execute_tool"})
        llm = attrs(by_op["chat"])
        self.assertEqual(llm["gen_ai.request.model"], "stub-extractor")
        self.assertGreater(int(llm["gen_ai.usage.input_tokens"]), 0)
        self.assertEqual(by_op["chat"]["name"], "chat stub-extractor")
        ret = attrs(by_op["retrieval"])
        self.assertEqual(ret["agentguard.retrieval.document_ids"]["values"][0]["stringValue"], "kb/disk-policy@v1")
        tool = by_op["execute_tool"]
        self.assertEqual(tool["status"], {"code": 2, "message": "ValueError"})
        self.assertEqual(attrs(tool)["error.type"], "ValueError")
        self.assertLessEqual(int(tool["startTimeUnixNano"]), int(tool["endTimeUnixNano"]))

    def test_batching(self):
        exp = OTLPExporter(endpoint=self.url, batch_size=2)
        ev = {"trace_id": "2525ea9d-5d85-4328-9ec7-0eda6c1c33d7", "span_id": "8f1c2306-f61c-4b53-99b9-cf2ca0e9d615",
              "agent_name": "a", "status": "SUCCESS", "timestamp": 1.0, "latency_ms": 1}
        exp.export(ev)
        self.assertEqual(_Receiver.bodies, [])
        exp.export(ev)
        self.assertEqual(len(_Receiver.bodies), 1)
        exp.export(ev)
        exp.flush()
        self.assertEqual(len(_Receiver.bodies), 2)
        self.assertEqual(to_otlp_span(ev)["kind"], 1)


if __name__ == "__main__":
    unittest.main()
