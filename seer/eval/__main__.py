#!/usr/bin/env python3
"""Measure whether AgentGuard's investigation explanations are accurate.

    SPLUNK_MOCK=1 python -m seer.eval            # table + .agentguard/eval/report.json
    SPLUNK_MOCK=1 python -m seer.eval --json     # machine-readable only

Two measurements over every ground-truth scenario:

1. Auditor accuracy — correct explanations (and faithful paraphrases) must be
   accepted; explanations with a planted mistake must be rejected.
2. Root-cause accuracy — the full pipeline's verdict and claims must name the
   scenario's true status, agent, tool and error type.

Exit code 1 if anything is missed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SPLUNK_MOCK", "1")

from mcp_server import fixtures  # noqa: E402
from seer.eval.cases import build_cases, use_scenario  # noqa: E402
from seer.fsm import InvestigationMachine  # noqa: E402
from seer.verdict import audit_analysis  # noqa: E402


def run_auditor_cases(scenarios: List[str]) -> List[Dict[str, Any]]:
    rows = []
    for name in scenarios:
        for case in build_cases(name):
            audit = audit_analysis(case.analysis, evidence=case.context)
            accepted = bool(audit["ok"])
            rows.append(
                {
                    "scenario": case.scenario,
                    "case": case.name,
                    "planted": case.planted,
                    "should_pass": case.should_pass,
                    "accepted": accepted,
                    "correct": accepted == case.should_pass,
                    "notes": audit["notes"],
                }
            )
    return rows


def run_root_cause(scenarios: List[str]) -> List[Dict[str, Any]]:
    rows = []
    for name in scenarios:
        with use_scenario(name) as sc:
            m = InvestigationMachine()
            result = m.run_to_completion(minutes=60, remediate=False, publish_hec=False)
            v = result.get("verdict") or {}
            exp = sc.expected
            claims = {c.get("type"): c.get("value") for c in v.get("claims") or []}
            first_tool = next(
                (c.get("value") for c in v.get("claims") or [] if c.get("type") == "tool"), None
            )
            got = {
                "verdict": v.get("status"),
                "agent_name": claims.get("agent") if exp["verdict"] != "CLEAR" else None,
                "tool_name": first_tool,
                "error_type": claims.get("error_type"),
            }
            if "root_document" in exp:
                got["root_document"] = claims.get("llm_context")
            if "code_function" in exp:
                got["code_function"] = (m.context.get("analysis") or {}).get("fix_target")
            want = {k: exp.get(k) for k in got}
            mismatches = [k for k in got if got[k] != want[k]]
            audited = v.get("auditor_ok", exp["verdict"] == "CLEAR")
            if not audited:
                mismatches.append("auditor_ok")
            rows.append(
                {
                    "scenario": name,
                    "expected": want,
                    "got": got,
                    "auditor_ok": audited,
                    "correct": not mismatches,
                    "mismatches": mismatches,
                }
            )
    return rows


def summarize(aud: List[Dict[str, Any]], rc: List[Dict[str, Any]]) -> Dict[str, Any]:
    wrong = [r for r in aud if not r["should_pass"]]
    right = [r for r in aud if r["should_pass"]]
    caught = sum(1 for r in wrong if not r["accepted"])
    accepted = sum(1 for r in right if r["accepted"])
    by_kind: Dict[str, Dict[str, int]] = {}
    for r in wrong:
        k = by_kind.setdefault(r["case"], {"caught": 0, "total": 0})
        k["total"] += 1
        k["caught"] += 0 if r["accepted"] else 1
    return {
        "wrong_caught": caught,
        "wrong_total": len(wrong),
        "recall": round(caught / len(wrong), 4) if wrong else 1.0,
        "correct_accepted": accepted,
        "correct_total": len(right),
        "acceptance": round(accepted / len(right), 4) if right else 1.0,
        "root_cause_correct": sum(1 for r in rc if r["correct"]),
        "root_cause_total": len(rc),
        "mistakes_by_kind": by_kind,
        "passed": caught == len(wrong) and accepted == len(right) and all(r["correct"] for r in rc),
    }


def print_report(aud, rc, summary) -> None:
    scenarios = list(dict.fromkeys(r["scenario"] for r in aud))
    kinds = list(dict.fromkeys(r["case"] for r in aud))
    cell = {(r["scenario"], r["case"]): r for r in aud}
    w = max(len(k) for k in kinds) + 2
    print("\nAuditor — ✓ = right call (accepted a correct one / rejected a wrong one)\n")
    print("".ljust(w) + "".join(s[:18].ljust(20) for s in scenarios))
    for k in kinds:
        line = k.ljust(w)
        for s in scenarios:
            r = cell.get((s, k))
            if r is None:
                line += "–".ljust(20)
                continue
            verb = "accepted" if r["accepted"] else "rejected"
            line += (("✓ " if r["correct"] else "✗ ") + verb).ljust(20)
        print(line)

    print("\nRoot cause — full pipeline vs ground truth\n")
    for r in rc:
        mark = "✓" if r["correct"] else "✗"
        g = r["got"]
        print(
            f"  {mark} {r['scenario']:<22} {g['verdict']:<11} "
            f"agent={g['agent_name']} tool={g['tool_name']} error={g['error_type']}"
            + (f" doc={g['root_document']}" if "root_document" in g else "")
            + (f" fix→{g['code_function']}" if g.get("code_function") else "")
            + (f"   MISMATCH {r['mismatches']}" if r["mismatches"] else "")
        )

    misses = [r for r in aud if not r["correct"]]
    if misses:
        print("\nMisses:")
        for r in misses:
            print(f"  ✗ {r['scenario']}/{r['case']} ({r['planted'] or 'correct'}): {r['notes']}")

    s = summary
    print(
        f"\nWrong explanations caught:   {s['wrong_caught']}/{s['wrong_total']}  ({s['recall']:.0%})"
        f"\nCorrect explanations kept:   {s['correct_accepted']}/{s['correct_total']}  ({s['acceptance']:.0%})"
        f"\nRoot cause correct:          {s['root_cause_correct']}/{s['root_cause_total']}"
        f"\n\n{'PASS' if s['passed'] else 'FAIL'}"
    )


def main(argv: List[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="python -m seer.eval", description=__doc__.split("\n")[0])
    p.add_argument("--scenario", action="append", help="Limit to scenario (repeatable)")
    p.add_argument("--json", action="store_true", help="Print JSON report only")
    p.add_argument("--out", default=".agentguard/eval/report.json", help="Report path ('' to skip)")
    args = p.parse_args(argv)

    scenarios = args.scenario or fixtures.list_scenarios()
    aud = run_auditor_cases(scenarios)
    rc = run_root_cause(scenarios)
    summary = summarize(aud, rc)
    report = {"summary": summary, "auditor_cases": aud, "root_cause": rc}

    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print_report(aud, rc, summary)
        if args.out:
            print(f"Report: {args.out}")
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
