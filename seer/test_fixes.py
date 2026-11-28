"""Phase 4: remediation targets the function that failed, edits are AST-placed,
and an applied fix lands on its own branch and actually fixes the demo agent."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["SPLUNK_MOCK"] = "1"

from seer import fixes  # noqa: E402
from seer.apply_fix import apply_on_branch  # noqa: E402
from seer.eval.cases import investigation_context, use_scenario  # noqa: E402
from seer.remediate import apply_edits  # noqa: E402
from seer.verdict import write_analysis  # noqa: E402
from tracestore.fixture import list_scenarios, load_scenario  # noqa: E402


class TargetTests(unittest.TestCase):
    def test_target_matches_ground_truth(self):
        for name in list_scenarios():
            exp = load_scenario(name, now=time.time()).expected
            with self.subTest(scenario=name), use_scenario(name) as sc:
                a = write_analysis(investigation_context(sc))
                self.assertEqual(a["fix_target"], exp.get("code_function"))
                if exp["verdict"] == "CLEAR":
                    self.assertEqual(a["proposed_edits"], [])
                else:
                    paths = {e["path"] for e in a["proposed_edits"]}
                    self.assertEqual(len(paths), 1)
                    self.assertNotIn("monitors.py", "".join(paths)) if name == "rag_stale_doc" else None

    def test_validation_error_is_not_patched(self):
        ctx = {
            "span_tree": {"spans": [{
                "span_id": "s1", "tool_name": "cfg.apply", "status": "FAILED", "error_type": "ValueError",
                "code_function": "app.cfg:apply", "code_filepath": "app/cfg.py",
            }]},
            "evidence_chain": {"failing_span": "s1", "stale_document": None},
        }
        out = fixes.propose(ctx, hint="REGRESSION", error_type="ValueError", tool_name="cfg.apply")
        self.assertEqual(out["edits"], [])
        self.assertEqual(out["target"], "app.cfg:apply")
        self.assertIn("bad input", out["note"])

    def test_no_code_location_no_edit(self):
        ctx = {"span_tree": {"spans": [{"span_id": "s1", "tool_name": "t", "status": "FAILED"}]}}
        out = fixes.propose(ctx, hint="REGRESSION", error_type="RuntimeError", tool_name="t")
        self.assertEqual(out["edits"], [])


SOURCE = textwrap.dedent('''\
    """mod"""
    import os
    try:
        import json
    except ImportError:
        json = None

    def deco(fn):
        return fn


    @deco
    def target(x):
        return x


    class K:
        def method(self):
            return 1
''')


class EditTests(unittest.TestCase):
    def _apply(self, edits):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "mod.py").write_text(SOURCE)
            return apply_edits(edits, dry_run=False, root=Path(tmp)), Path(tmp, "mod.py").read_text()

    def test_helper_after_imports_and_decorator_innermost(self):
        res, text = self._apply([
            {"path": "mod.py", "action": "add_helper", "marker": "def helper(", "text": "\n\ndef helper(fn):\n    return fn\n"},
            {"path": "mod.py", "action": "decorate_function", "function": "target", "decorator": "@helper"},
            {"path": "mod.py", "action": "decorate_function", "function": "K.method", "decorator": "@staticmethod"},
        ])
        self.assertTrue(res["ok"], res)
        lines = text.splitlines()
        self.assertLess(lines.index("    json = None"), lines.index("def helper(fn):"))
        i = lines.index("def target(x):")
        self.assertEqual(lines[i - 2:i], ["@deco", "@helper"])
        j = lines.index("    def method(self):")
        self.assertEqual(lines[j - 1], "    @staticmethod")

    def test_idempotent(self):
        edit = [
            {"path": "mod.py", "action": "add_helper", "marker": "def helper(", "text": "\n\ndef helper(fn):\n    return fn\n"},
            {"path": "mod.py", "action": "decorate_function", "function": "target", "decorator": "@helper"},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "mod.py").write_text(SOURCE)
            apply_edits(edit, dry_run=False, root=Path(tmp))
            once = Path(tmp, "mod.py").read_text()
            apply_edits(edit, dry_run=False, root=Path(tmp))
            self.assertEqual(once, Path(tmp, "mod.py").read_text())

    def test_missing_function(self):
        res, _ = self._apply([{"path": "mod.py", "action": "decorate_function", "function": "nope", "decorator": "@x"}])
        self.assertFalse(res["ok"])
        self.assertIn("not found", res["error"])

    def test_latest_versions_helper(self):
        ns = {}
        exec(fixes.HELPERS["_agentguard_latest_versions"], ns)
        wrapped = ns["_agentguard_latest_versions"](lambda: [
            {"doc_id": "a", "version": 1}, {"doc_id": "b", "version": 3}, {"doc_id": "a", "version": 2},
        ])
        self.assertEqual([(d["doc_id"], d["version"]) for d in wrapped()], [("a", 2), ("b", 3)])

    def test_retry_helper(self):
        ns = {}
        exec(fixes.HELPERS["_agentguard_retry"], ns)
        calls = []

        @ns["_agentguard_retry"](RuntimeError, attempts=3, backoff_s=0)
        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("x")
            return "ok"

        self.assertEqual(flaky(), "ok")
        self.assertEqual(len(calls), 3)


class ApplyOnBranchTests(unittest.TestCase):
    """Done-when: the diff touches the failing function and --verify-fix shows the failure gone."""

    def test_rag_fix_on_branch_verifies(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        repo = tmp / "repo"
        (repo / "demo" / "agents").mkdir(parents=True)
        shutil.copytree(ROOT / "sdk" / "agentguard", repo / "sdk" / "agentguard",
                        ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(ROOT / "demo" / "agents" / "rag_agent.py", repo / "demo" / "agents" / "rag_agent.py")
        for init in ("demo/__init__.py", "demo/agents/__init__.py"):
            (repo / init).write_text("")
        git = lambda *a: subprocess.run(["git", "-C", str(repo), *a], check=True, capture_output=True, text=True).stdout  # noqa: E731
        git("init", "-q", "-b", "main")
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
        before = (repo / "demo/agents/rag_agent.py").read_text()

        with use_scenario("rag_stale_doc") as sc:
            a = write_analysis(investigation_context(sc))
        out = apply_on_branch(a["proposed_edits"], branch="seer/test", repo=repo,
                              verify_target=a["fix_target"])
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["files"], ["demo/agents/rag_agent.py"])
        v = out["verification"]
        self.assertTrue(v["fixed"], v)
        self.assertEqual(v["before"]["failed"], v["before"]["runs"])
        self.assertEqual(v["after"]["failed"], 0)
        # checkout untouched, branch has the fix, worktree cleaned up
        self.assertEqual((repo / "demo/agents/rag_agent.py").read_text(), before)
        self.assertIn("@_agentguard_latest_versions", git("show", "seer/test:demo/agents/rag_agent.py"))
        self.assertEqual(len(git("worktree", "list").strip().splitlines()), 1)
        # refuses to clobber an existing branch
        self.assertFalse(apply_on_branch(a["proposed_edits"], branch="seer/test", repo=repo)["ok"])


if __name__ == "__main__":
    unittest.main()
