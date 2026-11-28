"""Apply a validated remediation on its own git branch, and optionally verify it.

The current checkout is never modified: a temporary ``git worktree`` is created
on a new branch from HEAD, the edits are written and committed there, and the
worktree is removed. Only the branch remains.

``verify`` re-runs a known harness for the target module twice — on HEAD and on
the fix branch — and compares how many runs failed. Harnesses exist only where
the failure can be reproduced on demand (the demo RAG agent); for anything else
verification is reported as skipped rather than guessed.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import remediate

# module → (script, args) that reproduces the failure and prints spans as JSON lines
HARNESSES = {
    "demo.agents.rag_agent": ("demo/agents/rag_agent.py", ["--fault", "stale_doc", "--runs", "5", "--stdout"]),
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def repo_root(start: Optional[Path] = None) -> Path:
    return Path(_git(start or Path.cwd(), "rev-parse", "--show-toplevel"))


def apply_on_branch(
    edits: List[Dict[str, Any]],
    *,
    branch: str,
    repo: Optional[Path] = None,
    message: Optional[str] = None,
    verify_target: Optional[str] = None,
) -> Dict[str, Any]:
    repo = repo_root(repo)
    if not edits:
        return {"ok": False, "error": "no edits to apply"}
    try:
        _git(repo, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        return {"ok": False, "error": f"branch {branch!r} already exists"}
    except subprocess.CalledProcessError:
        pass

    tmp = Path(tempfile.mkdtemp(prefix="agentguard-fix-"))
    wt = tmp / "wt"
    _git(repo, "worktree", "add", "--quiet", "-b", branch, str(wt), "HEAD")
    try:
        result = remediate.apply_edits(edits, dry_run=False, root=wt)
        if not result.get("ok"):
            _git(repo, "worktree", "remove", "--force", str(wt))
            _git(repo, "branch", "-D", branch)
            return {"ok": False, "error": result.get("error"), "branch": None}
        _git(wt, "add", "-A")
        msg = message or "AgentGuard seer remediation"
        _git(wt, "-c", "user.name=AgentGuard Seer", "-c", "user.email=seer@agentguard.invalid",
             "commit", "--quiet", "-m", msg)
        out = {
            "ok": True,
            "branch": branch,
            "commit": _git(wt, "rev-parse", "HEAD"),
            "files": result.get("files"),
            "diff": result.get("unified_diff"),
        }
        if verify_target is not None:
            out["verification"] = verify(verify_target, before=repo, after=wt)
        return out
    finally:
        try:
            _git(repo, "worktree", "remove", "--force", str(wt))
        except subprocess.CalledProcessError:
            pass


def _failures(root: Path, script: str, args: List[str]) -> Dict[str, int]:
    proc = subprocess.run(
        [sys.executable, script, *args], cwd=root, capture_output=True, text=True, timeout=120
    )
    runs = failed = 0
    for line in proc.stdout.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if event.get("span_kind") == "agent" and not event.get("parent_span_id"):
            runs += 1
            failed += event.get("status") in ("FAILED", "TIMEOUT")
    return {"runs": runs, "failed": failed, "exit_code": proc.returncode}


def verify(code_function: str, *, before: Path, after: Path) -> Dict[str, Any]:
    module = code_function.split(":", 1)[0]
    harness = HARNESSES.get(module)
    if harness is None:
        return {"skipped": True, "reason": f"no reproduction harness for {module}"}
    script, args = harness
    b, a = _failures(before, script, args), _failures(after, script, args)
    return {
        "skipped": False,
        "harness": " ".join([script, *args]),
        "before": b,
        "after": a,
        "fixed": b["failed"] > 0 and a["failed"] == 0 and a["runs"] == b["runs"],
    }
