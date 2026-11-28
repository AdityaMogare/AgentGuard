#!/usr/bin/env python3
"""AgentGuard walkthrough — from an instrumented agent failing to a verified fix.

    python scripts/walkthrough.py               # pauses between acts (when run in a terminal)
    python scripts/walkthrough.py --auto        # straight through (CI / recordings)
    python scripts/walkthrough.py --open        # also open the HTML report at the end

Needs only Python + this repo's requirements. Spans go through the real ingest
path into a throwaway SQLite database under .agentguard/walkthrough/ — or into
``--database-url`` if you pass one (its agent runs are deleted first, so point
it only at a demo database). No Splunk. Each act prints the command it runs.

Acts: 1 healthy runs · 2 inject a stale-document fault · 3 governed investigation
· 4 ledger integrity · 5 is the explanation accurate? · 6 HTML report ·
7 fix on a branch + verify (in a temporary clone; your repo is not touched).
"""
from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / ".agentguard" / "walkthrough"
PY = sys.executable
TTY = sys.stdout.isatty()


def c(code: str, text: str) -> str:
    return f"\033[{code}m{text}\033[0m" if TTY else text


def act(n: int, title: str, say: str) -> None:
    print("\n" + c("1;36", f"━━ Act {n} — {title} ") + c("36", "━" * max(0, 60 - len(title))))
    print(c("2", say))


def run(cmd, *, env=None, cwd=None, check=True, quiet=False):
    shown = " ".join(shlex.quote(str(x)) for x in cmd)
    print(c("33", f"$ {shown}"))
    proc = subprocess.run([str(x) for x in cmd], cwd=cwd or ROOT, env=env, capture_output=True, text=True)
    if check and proc.returncode != 0:
        print(proc.stdout[-2000:], proc.stderr[-2000:], sep="\n")
        raise SystemExit(f"command failed ({proc.returncode}): {shown}")
    if not quiet and proc.stdout.strip() and not proc.stdout.lstrip().startswith(("{", "[")):
        print("  " + proc.stdout.strip().replace("\n", "\n  "))
    return proc


def pause(args) -> None:
    if args.interactive:
        try:
            input(c("2", "  ↵ next act "))
        except EOFError:
            pass


def agent_runs(env, fault: str, runs: int, path: Path) -> None:
    proc = run([PY, "demo/agents/rag_agent.py", "--fault", fault, "--runs", str(runs), "--stdout"], env=env, quiet=True)
    path.write_text(proc.stdout)
    roots = [json.loads(l) for l in proc.stdout.splitlines() if l.startswith("{")]
    roots = [e for e in roots if e.get("span_kind") == "agent"]
    failed = sum(e["status"] != "SUCCESS" for e in roots)
    print(f"  rag_agent: {len(roots)} runs, {failed} failed  →  {path.relative_to(ROOT)}")
    run([PY, "manage.py", "ingest_spans", path], env=env, cwd=ROOT / "backend")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--auto", action="store_true", help="Don't pause between acts")
    p.add_argument("--open", action="store_true", help="Open the HTML report when done")
    p.add_argument("--runs", type=int, default=20)
    p.add_argument("--skip-fix", action="store_true", help="Skip act 7 (needs git)")
    p.add_argument("--database-url", default=None,
                   help="Use this database instead of a throwaway SQLite file (its agent runs are DELETED)")
    args = p.parse_args(argv)
    args.interactive = not args.auto and sys.stdin.isatty()

    OUT.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env.update({"AGENTGUARD_STORE": "postgres", "SPLUNK_MOCK": "0", "PYTHONPATH": str(ROOT)})
    env.pop("AGENTGUARD_SCENARIO", None)
    for k in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        env.pop(k, None)
    if args.database_url:
        env["DATABASE_URL"] = args.database_url
    else:  # never touch whatever DATABASE_URL points at in the caller's shell
        db = OUT / "walkthrough.sqlite3"
        db.unlink(missing_ok=True)
        env["DATABASE_URL"] = f"sqlite:///{db}"
    print(c("1", "AgentGuard walkthrough") + c("2", f"  · store=postgres (Django ORM) · DATABASE_URL={env['DATABASE_URL']}"))
    run([PY, "manage.py", "migrate", "--noinput", "-v", "0"], env=env, cwd=ROOT / "backend")
    run([PY, "manage.py", "shell", "-c", "from api.agent_models import AgentRun; AgentRun.objects.all().delete()"],
        env=env, cwd=ROOT / "backend", quiet=True)

    # ── 1 ───────────────────────────────────────────────────────────────────
    act(1, "Instrumented agent, healthy baseline",
        "A RAG agent (retrieval → LLM → tool) traced by the SDK: every run is one trace with\n"
        "agent, retrieval (ranked documents), llm (context_doc_ids) and tool spans.")
    agent_runs(env, "none", args.runs, OUT / "healthy.jsonl")
    pause(args)

    # ── 2 ───────────────────────────────────────────────────────────────────
    act(2, "Inject a realistic failure",
        "The search index now ranks an archived policy (kb/disk-policy@v1, 80%) above the current\n"
        "one (v2, 90%). The LLM faithfully answers 80%; config.apply_threshold rejects it.\n"
        "The tool is where it fails — not why.")
    agent_runs(env, "stale_doc", args.runs, OUT / "stale_doc.jsonl")
    pause(args)

    # ── 3 ───────────────────────────────────────────────────────────────────
    act(3, "Governed investigation (no Splunk)",
        "One legal path: detect → localize → correlate → analyze → audit → remediate → publish.\n"
        "Queries are built by code; the verdict is a set of claims, each citing a span or result.")
    ledger = OUT / "ledger.jsonl"
    ledger.unlink(missing_ok=True)
    proc = run([PY, "-m", "seer", "investigate", "--agent", "rag_agent", "--no-hec",
                "--ledger", ledger, "--report", OUT / "report.html"], env=env, quiet=True)
    result = json.loads(proc.stdout)
    for st in result["steps"]:
        print(f"  {c('32', '✓')} {st['action']:<10} {st['detail']}")
    v = result["verdict"]
    print("\n  " + c("1", f"{v['status']}: ") + v["root_cause"])
    print("  " + c("2", "fix: " + v["recommendation"]))
    print("\n  claims (each checked against the evidence it cites):")
    for cl in v["claims"]:
        val = f"{cl['value']}" + (f" #{cl['rank']}" if cl.get("rank") is not None else "")
        print(f"    {c('32', cl['result']):<20} {(cl.get('field') or cl['type']):<14} {val:<28} {c('2', str(cl['cite'])[:46])}")
    pause(args)

    # ── 4 ───────────────────────────────────────────────────────────────────
    act(4, "Is the trail intact?",
        "Every step and refusal is hash-chained. Verify the ledger, then edit one word and verify again.")
    ok = json.loads(run([PY, "-m", "seer.verify", ledger], env=env, quiet=True).stdout)
    print(f"  original: ok={ok['ok']} entries={ok['entries']} head={ok['head'][:16]}…")
    tampered = OUT / "ledger.tampered.jsonl"
    tampered.write_text(ledger.read_text().replace("ValueError", "TimeoutError", 1))
    bad = run([PY, "-m", "seer.verify", tampered], env=env, check=False, quiet=True)
    out = json.loads(bad.stdout)
    print(f"  tampered: ok={out['ok']} (exit {bad.returncode}) — {out['errors'][0]}")
    pause(args)

    # ── 5 ───────────────────────────────────────────────────────────────────
    act(5, "Is the explanation accurate?",
        "Re-run the auditor from the ledger alone — first on the sealed explanation, then on a\n"
        "plausible wrong one that blames the tool.")
    good = json.loads(run([PY, "-m", "seer", "audit", ledger], env=env, quiet=True).stdout)
    print(f"  sealed explanation: {'grounded' if good['audit']['ok'] else 'REJECTED'} {good['audit']['claim_summary']}")
    wrong = "config.apply_threshold raised TimeoutError calling the disk API."
    w = run([PY, "-m", "seer", "audit", ledger, "--root-cause", wrong], env=env, check=False, quiet=True)
    wa = json.loads(w.stdout)["audit"]
    print(f"  \"{wrong}\"\n    → {c('31', 'REJECTED')}: {wa['notes']}")
    print("\n  Measured over every ground-truth scenario and 14 kinds of planted mistake:")
    ev = run([PY, "-m", "seer.eval", "--out", OUT / "eval.json"], env={**env, "SPLUNK_MOCK": "1", "AGENTGUARD_STORE": ""}, quiet=True)
    for line in ev.stdout.splitlines():
        if line.startswith(("Wrong", "Correct", "Root cause correct", "PASS", "FAIL")):
            print("    " + line)
    pause(args)

    # ── 6 ───────────────────────────────────────────────────────────────────
    act(6, "See it", "One self-contained page: steps, evidence chain, claims ↔ spans, span tree, diff.")
    report = OUT / "report.html"
    print(f"  {report}")
    if args.open:
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        if shutil.which(opener):
            subprocess.run([opener, str(report)], check=False)
    pause(args)

    # ── 7 ───────────────────────────────────────────────────────────────────
    act(7, "Fix and confirm",
        "Target the function the evidence points at (the retriever, not the tool), commit the fix on\n"
        "a branch, and re-run the failure before/after. Done in a temporary clone of HEAD.")
    if args.skip_fix or not shutil.which("git") or not (ROOT / ".git").exists():
        print("  skipped (needs git and a git checkout)")
    else:
        tmp = Path(tempfile.mkdtemp(prefix="agentguard-walkthrough-"))
        try:
            clone = tmp / "repo"
            run(["git", "clone", "--quiet", "--no-hardlinks", ROOT, clone], quiet=True)
            proc = run([PY, "-m", "seer", "investigate", "--agent", "rag_agent", "--no-hec",
                        "--apply", "--branch", "seer/walkthrough-fix", "--verify-fix"],
                       env={**env, "PYTHONPATH": str(clone)}, cwd=clone, check=False, quiet=True)
            res = json.loads(proc.stdout).get("apply") or {}
            if res.get("ok"):
                vf = res["verification"]
                print(f"  branch {res['branch']} @ {res['commit'][:10]} — {', '.join(res['files'])}")
                print(f"  before: {vf['before']['failed']}/{vf['before']['runs']} runs failed   "
                      f"after: {vf['after']['failed']}/{vf['after']['runs']}   "
                      + (c("32", "FIXED") if vf["fixed"] else c("31", "NOT FIXED")))
                for line in (res.get("diff") or "").splitlines():
                    if line.startswith("+@") or line.startswith("+def "):
                        print("    " + c("32", line))
            else:
                print(f"  could not apply: {res.get('error')}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    print("\n" + c("1;32", "Done.") + f" Artifacts in {OUT.relative_to(ROOT)}/ (ledger, report.html, eval.json).")
    print(c("2", "Optional: the same flow on Splunk (AGENTGUARD_STORE=splunk) or from Claude via the MCP server — see README."))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
