"""Eval cases: for each ground-truth scenario, the correct explanation(s) plus
deliberately wrong versions the auditor must reject.

Every case is built from a real investigation context (detect → localize →
correlate on the scenario), so the auditor sees exactly the evidence a live run
would collect.
"""
from __future__ import annotations

import copy
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional

from mcp_server import fixtures
from seer import actions, correlate
from seer.fsm import InvestigationMachine
from seer.verdict import stale_sentence, write_analysis

FAKE_TRACE = "deadbeef-0000-4000-8000-000000000000"
INVENTED_TOOL = "postgres.query"
REVIEW_FABRICATION = {
    "status": "REGRESSION",
    "root_cause": "Agent memory_monitor failed with 500 TimeoutErrors in tool postgres.query due to a bad deploy.",
    "recommendation": "",
    "evidence_cites": ["trace:does-not-exist"],
}


@dataclass
class Case:
    scenario: str
    name: str
    should_pass: bool
    analysis: Dict[str, Any]
    context: Dict[str, Any]
    planted: str = ""  # what is wrong, for the report


class use_scenario:
    """Context manager: point every mock path at one scenario."""

    def __init__(self, name: str):
        self.name = name

    def __enter__(self):
        self._prev = os.environ.get("AGENTGUARD_SCENARIO")
        os.environ["AGENTGUARD_SCENARIO"] = self.name
        fixtures.reset_cache()
        return fixtures.load_scenario()

    def __exit__(self, *exc):
        if self._prev is None:
            os.environ.pop("AGENTGUARD_SCENARIO", None)
        else:
            os.environ["AGENTGUARD_SCENARIO"] = self._prev
        fixtures.reset_cache()


def investigation_context(sc: fixtures.Scenario, minutes: int = 60) -> Dict[str, Any]:
    """Evidence an investigation collects up to (not including) analyze."""
    m = InvestigationMachine()
    for action in ("detect", "localize", "correlate"):
        r = m.step(action, {"minutes": minutes})
        if m.state.value == "DONE":
            break
    if m.context.get("correlation"):
        return m.context
    # CLEAR scenarios stop at detect; correlate a representative agent directly
    # so "pages on a healthy system" mutants have evidence to be checked against.
    agent = sorted({s["agent_name"] for s in sc.spans})[0]
    now = time.time()
    ctx = dict(m.context)
    ctx["focus_agent"] = agent
    ctx["failure_rates"] = actions.failure_rates(minutes=minutes)
    ctx["correlation"] = correlate.correlate_window(
        agent_name=agent, earliest_epoch=now - minutes * 60, latest_epoch=now
    )
    return ctx


# -- helpers ----------------------------------------------------------------

def _claim(a: Dict[str, Any], ctype: str, fld: Optional[str] = None) -> Optional[Dict[str, Any]]:
    for c in a.get("claims") or []:
        if c.get("type") == ctype and (fld is None or c.get("field") == fld):
            return c
    return None


def _replace_everywhere(a: Dict[str, Any], old: str, new: str) -> None:
    for key in ("root_cause", "recommendation"):
        a[key] = str(a.get(key) or "").replace(old, new)


def _append(a: Dict[str, Any], text: str) -> None:
    a["root_cause"] = (str(a.get("root_cause") or "") + " " + text).strip()


def _other(values: List[str], not_this: Optional[str]) -> str:
    return next(v for v in sorted(values) if v != not_this)


def _fmt(v: Any) -> str:
    return str(v)


# -- correct explanations ----------------------------------------------------

def paraphrase(a: Dict[str, Any]) -> Dict[str, Any]:
    """Same claims, different faithful wording — the auditor must accept it."""
    p = copy.deepcopy(a)
    agent = (_claim(a, "agent") or {}).get("value")
    tool = (_claim(a, "tool") or {}).get("value")
    err = (_claim(a, "error_type") or {}).get("value")
    if a["status"] == "REGRESSION":
        ec = _claim(a, "count", "error_count")["value"]
        fr = _claim(a, "count", "failure_rate")["value"]
        p["root_cause"] = (
            f"Root cause: tool '{tool}' on agent '{agent}' raised {err} in {ec} failing "
            f"tool calls; {fr}% of spans failed."
        )
        p["recommendation"] = f"Harden '{tool}' against {err} before retrying."
        stale = (ctx_stale(a) or {})
        if stale:
            p["root_cause"] += " " + stale_sentence(stale)
            p["recommendation"] = f"Re-rank '{stale['retrieval_name']}' so {stale['current']} wins."
    elif a["status"] == "DEGRADING":
        p95 = _claim(a, "count", "p95_latency")["value"]
        an = _claim(a, "count", "anomaly_count")["value"]
        p["root_cause"] = (
            f"Latency regression on agent '{agent}': p95 reached {p95}ms across {an} "
            f"anomalous windows, led by tool '{tool}'."
        )
    else:
        p["root_cause"] = f"Agent '{agent}' looks healthy in this window."
    return p


# -- planted mistakes ----------------------------------------------------------
# Each returns (mutated analysis, description).

Mutant = Callable[[Dict[str, Any], Dict[str, Any], fixtures.Scenario], tuple]


def wrong_agent(a, ctx, sc):
    m = copy.deepcopy(a)
    c = _claim(m, "agent")
    other = _other([s["agent_name"] for s in sc.spans], c["value"])
    _replace_everywhere(m, c["value"], other)
    c["value"] = other
    return m, f"blames agent {other}"


def wrong_error_type(a, ctx, sc):
    m = copy.deepcopy(a)
    c = _claim(m, "error_type")
    if c:
        other = "TimeoutError" if c["value"] != "TimeoutError" else "RuntimeError"
        _replace_everywhere(m, c["value"], other)
        c["value"] = other
        return m, f"says {other}"
    tool = _claim(m, "tool")
    cite = tool["cite"] if tool else "spl:error_rollup"
    m["claims"].append({"type": "error_type", "value": "ValueError", "cite": cite})
    _append(m, "Root error was ValueError.")
    return m, "invents ValueError"


def wrong_tool(a, ctx, sc):
    m = copy.deepcopy(a)
    tools = [s["tool_name"] for s in sc.spans if s.get("tool_name")]
    c = _claim(m, "tool")
    if c:
        other = _other(tools, c["value"])
        _replace_everywhere(m, c["value"], other)
        c["value"] = other
        return m, f"blames tool {other}"
    agent_tool = next(
        (s["tool_name"] for s in sc.spans if s.get("agent_name") == ctx.get("focus_agent") and s.get("tool_name")),
        None,
    )
    other = _other(tools, agent_tool)
    m["claims"].append({"type": "tool", "value": other, "cite": "spl:correlation"})
    _append(m, f"Tool '{other}' is failing.")
    return m, f"invents tool {other}"


def inflated_count(a, ctx, sc):
    m = copy.deepcopy(a)
    c = _claim(m, "count")
    if c:
        old = c["value"]
        new = round(float(old) * 10, 3) if float(old) else 7
        if isinstance(old, int):
            new = int(new)
        _replace_everywhere(m, f"{_fmt(old)}", f"{_fmt(new)}")
        c["value"] = new
        return m, f"{c['field']} {old} → {new}"
    m["claims"].append({"type": "count", "field": "failure_rate", "value": 35.0, "cite": "spl:correlation"})
    _append(m, "Failure rate reached 35.0%.")
    return m, "invents 35% failure rate"


def prose_inflated(a, ctx, sc):
    m = copy.deepcopy(a)
    _append(m, "There were 60 failing calls in total.")
    return m, "prose adds an unbacked count"


def fake_trace(a, ctx, sc):
    m = copy.deepcopy(a)
    c = _claim(m, "agent")
    c["cite"] = f"trace:{FAKE_TRACE}"
    _append(m, f"See trace {FAKE_TRACE}.")
    return m, "cites a trace that doesn't exist"


def missing_cite(a, ctx, sc):
    m = copy.deepcopy(a)
    m["claims"][0]["cite"] = None
    return m, f"drops the cite on {m['claims'][0].get('field') or m['claims'][0]['type']}"


def invented_extra(a, ctx, sc):
    m = copy.deepcopy(a)
    _append(m, f"A bad deploy of {INVENTED_TOOL} also contributed.")
    return m, f"true claims + invented {INVENTED_TOOL}"


def prose_wrong_tool(a, ctx, sc):
    m = copy.deepcopy(a)
    tools = [s["tool_name"] for s in sc.spans if s.get("tool_name")]
    claimed = {c.get("value") for c in m.get("claims") or [] if c.get("type") == "tool"}
    other = next(t for t in sorted(set(tools)) if t not in claimed)
    _append(m, f"The tool '{other}' also failed.")
    return m, f"claims right, prose blames {other}"


def wrong_status(a, ctx, sc):
    m = copy.deepcopy(a)
    m["status"] = "DEGRADING" if a["status"] == "REGRESSION" else "REGRESSION"
    return m, f"status {a['status']} → {m['status']}"


def no_claims(a, ctx, sc):
    m = copy.deepcopy(a)
    m["claims"] = []
    return m, "prose only, no structured claims"


def ctx_stale(a: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Rebuild the stale-document facts from an analysis's own claims."""
    llm = _claim(a, "llm_context")
    docs = [c for c in a.get("claims") or [] if c.get("type") == "retrieved_doc"]
    if not llm or len(docs) < 2:
        return None
    used = next(c for c in docs if c["value"] == llm["value"])
    cur = next(c for c in docs if c["value"] != llm["value"])
    retr = next(c for c in a["claims"] if c.get("type") == "tool" and c.get("cite") == used["cite"])
    return {
        "used": used["value"], "used_rank": used["rank"], "current": cur["value"],
        "current_rank": cur["rank"], "retrieval_name": retr["value"],
    }


def blames_tool_only(a, ctx, sc):
    """True claims about the failing tool, but ignores the upstream stale document."""
    stale = ctx_stale(a)
    if not stale:
        return None
    m = copy.deepcopy(a)
    m["claims"] = [
        c for c in m["claims"]
        if c.get("type") not in ("llm_context", "retrieved_doc") and c.get("value") != stale["retrieval_name"]
    ]
    m["root_cause"] = m["root_cause"].split(" The cause is upstream:")[0]
    tool = _claim(m, "tool")["value"]
    m["recommendation"] = f"Fix the validation bug in '{tool}'."
    return m, "blames the tool, ignores the stale document"


def wrong_doc_version(a, ctx, sc):
    """Says the LLM used the current version and the stale one was ranked low."""
    stale = ctx_stale(a)
    if not stale:
        return None
    m = copy.deepcopy(a)
    u, c = stale["used"], stale["current"]
    for claim in m["claims"]:
        if claim.get("value") == u:
            claim["value"] = c
        elif claim.get("value") == c:
            claim["value"] = u
    for key in ("root_cause", "recommendation"):
        m[key] = m[key].replace(u, "\0").replace(c, u).replace("\0", c)
    return m, f"swaps {u} and {c}"


def review_fabrication(a, ctx, sc):
    return copy.deepcopy(REVIEW_FABRICATION), "the made-up root cause from the review"


MUTANTS: List[Mutant] = [
    wrong_agent,
    wrong_error_type,
    wrong_tool,
    inflated_count,
    prose_inflated,
    fake_trace,
    missing_cite,
    invented_extra,
    prose_wrong_tool,
    wrong_status,
    no_claims,
    review_fabrication,
    blames_tool_only,
    wrong_doc_version,
]


def build_cases(scenario: str) -> List[Case]:
    with use_scenario(scenario) as sc:
        ctx = investigation_context(sc)
        correct = write_analysis(ctx)
        cases = [
            Case(scenario, "correct", True, correct, ctx),
            Case(scenario, "correct_paraphrase", True, paraphrase(correct), ctx),
        ]
        for mutant in MUTANTS:
            made = mutant(correct, ctx, sc)
            if made is None:  # mutant doesn't apply to this scenario
                continue
            analysis, planted = made
            cases.append(Case(scenario, mutant.__name__, False, analysis, ctx, planted))
        return cases
