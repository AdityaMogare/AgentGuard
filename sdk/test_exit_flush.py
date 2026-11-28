"""Spans queued when a short script exits must still be exported."""
from __future__ import annotations

import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent

SCRIPT = textwrap.dedent(
    """
    import sys, time
    sys.path.insert(0, {sdk!r})
    import agentguard
    from agentguard import trace_agent, trace_tool
    from agentguard.exporters.base import SpanExporter

    class FileExporter(SpanExporter):
        def export(self, event):
            time.sleep(0.01)  # slower than the script, so spans are still queued at exit
            with open({out!r}, "a") as f:
                f.write(event["span_kind"] + "\\n")

    agentguard.configure(enable_splunk=False, enable_backend=False, exporters=[FileExporter()])

    @trace_tool("t")
    def tool():
        return 1

    @trace_agent(agent_name="a")
    def run():
        return tool()

    for _ in range(10):
        run()
    """
)


class ExitFlushTest(unittest.TestCase):
    def test_queued_spans_are_exported_at_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "spans.txt"
            script = Path(tmp) / "app.py"
            script.write_text(SCRIPT.format(sdk=str(HERE), out=str(out)))
            subprocess.run([sys.executable, str(script)], check=True, timeout=30)
            kinds = out.read_text().split()
        self.assertEqual(len(kinds), 20)
        self.assertEqual(kinds.count("agent"), 10)


if __name__ == "__main__":
    unittest.main()
