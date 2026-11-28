"""Render an investigation ledger as one self-contained HTML page.

    python -m seer report .agentguard/ledgers/<run_id>.jsonl -o report.html

No server, no CDN: inline CSS/JS only. The ledger is re-verified while the page
is generated, so the integrity badge reflects the file as it is now.
"""
from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any, Dict, List, Optional

from .ledger import load_ledger_file, verify_ledger

FAILED = ("FAILED", "TIMEOUT")


def _e(v: Any) -> str:
    return html.escape("" if v is None else str(v), quote=True)


def _outputs(rows: List[Dict[str, Any]], action: str) -> Dict[str, Any]:
    for r in reversed(rows):
        if r.get("action") == action and r.get("kind") != "refuse":
            return r.get("outputs") or {}
    return {}


def _verdict(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    for r in reversed(rows):
        v = (r.get("outputs") or {}).get("verdict")
        if isinstance(v, dict) and v:
            return v
    for r in reversed(rows):  # CLEAR runs seal the verdict as the step output itself
        out = r.get("outputs") or {}
        if out.get("status") == "CLEAR":
            return out
    return {}


# -- sections ---------------------------------------------------------------------

def _timeline(rows: List[Dict[str, Any]]) -> str:
    items = []
    for r in rows:
        cls = "refuse" if r.get("kind") == "refuse" else ("ok" if r.get("ok") else "bad")
        label = "refused" if r.get("kind") == "refuse" else f"{_e(r.get('state_before'))} → {_e(r.get('state_after'))}"
        items.append(
            f'<li class="step {cls}"><span class="dot"></span><div><b>{_e(r.get("action"))}</b>'
            f' <span class="muted">{label}</span><div class="detail">{_e(r.get("detail"))}</div></div></li>'
        )
    return f'<ol class="timeline">{"".join(items)}</ol>'


def _attrs_block(span: Dict[str, Any]) -> str:
    a = span.get("attributes") if isinstance(span.get("attributes"), dict) else {}
    if not a:
        return ""
    kind = span.get("span_kind")
    if kind == "retrieval":
        docs = a.get("documents") or []
        body = "".join(
            f"<tr><td>#{_e(d.get('rank'))}</td><td><code>{_e(d.get('doc_id'))}@v{_e(d.get('version'))}</code></td>"
            f"<td>{_e(d.get('score'))}</td><td class='muted'>{_e(d.get('snippet'))}</td></tr>"
            for d in docs
        )
        inner = (
            f"<div class='kv'><span>query</span>{_e(a.get('query'))}</div>"
            f"<table class='mini'><tr><th>rank</th><th>document</th><th>score</th><th>snippet</th></tr>{body}</table>"
        )
    elif kind == "llm":
        ctx = ", ".join(a.get("context_doc_ids") or []) or "—"
        inner = (
            f"<div class='kv'><span>model</span>{_e(a.get('model'))}</div>"
            f"<div class='kv'><span>context</span><code>{_e(ctx)}</code></div>"
            f"<div class='kv'><span>prompt</span>{_e(a.get('prompt'))}</div>"
            f"<div class='kv'><span>completion</span>{_e(a.get('completion'))}</div>"
        )
    else:
        inner = f"<pre>{_e(json.dumps(a, indent=2, default=str))}</pre>"
    return f"<details><summary>attributes</summary>{inner}</details>"


def _span_tree(spans: List[Dict[str, Any]], chain_ids: set) -> str:
    if not spans:
        return "<p class='muted'>No spans recorded for the primary trace.</p>"
    by_parent: Dict[Optional[str], List[Dict[str, Any]]] = {}
    ids = {s.get("span_id") for s in spans}
    for s in spans:
        parent = s.get("parent_span_id") if s.get("parent_span_id") in ids else None
        by_parent.setdefault(parent, []).append(s)
    max_lat = max(float(s.get("latency_ms") or 0) for s in spans) or 1.0

    def render(parent: Optional[str], depth: int) -> str:
        out = []
        for s in sorted(by_parent.get(parent, []), key=lambda x: float(x.get("timestamp") or 0)):
            kind = s.get("span_kind") or ("tool" if s.get("tool_name") else "agent")
            name = s.get("tool_name") or s.get("agent_name")
            failed = s.get("status") in FAILED
            width = max(2.0, 100.0 * float(s.get("latency_ms") or 0) / max_lat)
            classes = ["span", f"k-{kind}"] + (["failed"] if failed else []) + (["chain"] if s.get("span_id") in chain_ids else [])
            err = f" <span class='err'>{_e(s.get('error_type'))}</span>" if failed else ""
            code = f"<div class='muted small'><code>{_e(s.get('code_function'))}</code></div>" if s.get("code_function") else ""
            out.append(
                f'<div class="{" ".join(classes)}" id="span-{_e(s.get("span_id"))}" style="--depth:{depth}">'
                f'<div class="row"><span class="kind">{_e(kind)}</span><b>{_e(name)}</b>'
                f' <span class="status">{_e(s.get("status"))}</span>{err}'
                f'<span class="lat"><span class="bar" style="width:{width:.1f}%"></span>{_e(round(float(s.get("latency_ms") or 0), 1))} ms</span></div>'
                f'<div class="muted small">span {_e(str(s.get("span_id"))[:8])}…</div>{code}{_attrs_block(s)}</div>'
                + render(s.get("span_id"), depth + 1)
            )
        return "".join(out)

    return f'<div class="tree">{render(None, 0)}</div>'


def _chain(chain: Optional[Dict[str, Any]]) -> str:
    if not chain:
        return "<p class='muted'>No evidence chain (the failure has no LLM or retrieval steps before it).</p>"
    parts = []
    for link in chain.get("links") or []:
        sid = _e(link.get("span_id"))
        if link["kind"] == "llm":
            what = f"LLM <b>{_e(link.get('name'))}</b> answered from <code>{_e(', '.join(link.get('context_doc_ids') or []))}</code>"
        elif link["kind"] == "retrieval":
            docs = ", ".join(f"{d['ref']} #{d['rank']}" for d in link.get("documents") or [])
            what = f"retrieval <b>{_e(link.get('name'))}</b> returned <code>{_e(docs)}</code>"
        else:
            what = f"{_e(link['kind'])} <b>{_e(link.get('name'))}</b> {_e(link.get('status'))} ({_e(link.get('error_type'))})"
        parts.append(f'<li><a href="#span-{sid}" data-span="{sid}">{what}</a></li>')
    stale = chain.get("stale_document")
    note = (
        f"<p class='callout'>Stale document: the LLM used <code>{_e(stale['used'])}</code> "
        f"(rank #{_e(stale['used_rank'])}) while <code>{_e(stale['current'])}</code> ranked #{_e(stale['current_rank'])}.</p>"
        if stale else ""
    )
    return f'<ol class="chain">{"".join(parts)}</ol>{note}'


def _claims(claims: List[Dict[str, Any]]) -> str:
    if not claims:
        return "<p class='muted'>No structured claims.</p>"
    rows = []
    for c in claims:
        cite = str(c.get("cite") or "")
        sid = cite.split(":", 1)[1] if cite.startswith("span:") else ""
        link = f'<a href="#span-{_e(sid)}" data-span="{_e(sid)}">{_e(cite)}</a>' if sid else _e(cite) or "—"
        label = c.get("field") or c.get("type")
        rank = f" #{_e(c['rank'])}" if c.get("rank") is not None else ""
        rows.append(
            f"<tr class='r-{_e(c.get('result'))}'><td>{_e(label)}</td><td><code>{_e(c.get('value'))}{rank}</code></td>"
            f"<td>{link}</td><td><span class='pill'>{_e(c.get('result'))}</span>"
            f"{'<div class=muted small>' + _e(c.get('why')) + '</div>' if c.get('why') else ''}</td></tr>"
        )
    return f"<table class='claims'><tr><th>claim</th><th>value</th><th>cites</th><th>auditor</th></tr>{''.join(rows)}</table>"


def _diff(diff: str) -> str:
    if not diff:
        return "<p class='muted'>No code edit proposed.</p>"
    lines = []
    for line in diff.splitlines():
        cls = "add" if line.startswith("+") and not line.startswith("+++") else "del" if line.startswith("-") and not line.startswith("---") else "hdr" if line.startswith(("@@", "---", "+++")) else ""
        lines.append(f'<span class="{cls}">{_e(line)}</span>')
    body = "".join(lines)
    return f"<pre class='diff'>{body}</pre>"


CSS = """
:root{--bg:#f7f7f5;--panel:#fff;--ink:#1d1d1b;--muted:#6b6b66;--line:#e4e4df;--accent:#3b5bdb;
--ok:#2b8a3e;--okbg:#ebfbee;--bad:#c92a2a;--badbg:#fff5f5;--warn:#b35c00;--warnbg:#fff4e6;--code:#f1f1ee}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--panel:#1f1f1d;--ink:#ececea;--muted:#9d9d97;--line:#33332f;
--accent:#7c9cff;--ok:#69db7c;--okbg:#14261a;--bad:#ff8787;--badbg:#2c1717;--warn:#ffc078;--warnbg:#2d2213;--code:#2a2a27}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
main{max-width:1040px;margin:0 auto;padding:24px 16px 64px}h1{font-size:22px;margin:0 0 4px}h2{font-size:16px;margin:0 0 12px}
section{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:18px;margin:16px 0}
.muted{color:var(--muted)}.small{font-size:12px}code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12.5px}
code{background:var(--code);padding:1px 5px;border-radius:4px;overflow-wrap:anywhere}pre{background:var(--code);padding:12px;border-radius:8px;overflow:auto}
.head{display:flex;gap:12px;flex-wrap:wrap;align-items:center}.badge{display:inline-block;padding:3px 10px;border-radius:999px;font-weight:600;font-size:13px}
.s-REGRESSION{background:var(--badbg);color:var(--bad)}.s-DEGRADING{background:var(--warnbg);color:var(--warn)}.s-CLEAR{background:var(--okbg);color:var(--ok)}
.integrity.ok{background:var(--okbg);color:var(--ok)}.integrity.bad{background:var(--badbg);color:var(--bad)}
.root{font-size:16px;margin:12px 0 6px}.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}@media (max-width:760px){.grid{grid-template-columns:1fr}}
.timeline{list-style:none;padding:0;margin:0}.step{display:flex;gap:10px;padding:6px 0;border-left:2px solid var(--line);margin-left:6px;padding-left:14px;position:relative}
.step .dot{position:absolute;left:-7px;top:11px;width:12px;height:12px;border-radius:50%;background:var(--ok)}.step.refuse .dot{background:var(--warn)}.step.bad .dot{background:var(--bad)}
.detail{color:var(--muted);font-size:13px}
.tree .span{margin-left:calc(var(--depth)*22px);border:1px solid var(--line);border-radius:8px;padding:8px 10px;margin-bottom:6px;scroll-margin:80px;transition:box-shadow .2s}
.span .row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.kind{font-size:11px;text-transform:uppercase;letter-spacing:.04em;padding:1px 6px;border-radius:4px;background:var(--code);color:var(--muted)}
.k-retrieval .kind{color:var(--accent)}.k-llm .kind{color:var(--warn)}.span.failed{border-color:var(--bad);background:var(--badbg)}.err{color:var(--bad);font-weight:600}
.span.chain{box-shadow:inset 3px 0 0 var(--accent)}.span.flash{box-shadow:0 0 0 3px var(--accent)}.status{font-size:12px;color:var(--muted)}
.lat{margin-left:auto;font-size:12px;color:var(--muted);display:flex;align-items:center;gap:6px;min-width:150px}.bar{display:inline-block;height:6px;border-radius:3px;background:var(--accent);opacity:.6;max-width:90px}
details{margin-top:6px}summary{cursor:pointer;color:var(--muted);font-size:12px}.kv{font-size:13px;margin:4px 0}.kv span{display:inline-block;min-width:86px;color:var(--muted)}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top;font-size:13px}th{color:var(--muted);font-weight:500}
.table-wrap{overflow-x:auto}.mini td,.mini th{font-size:12px}
.pill{font-size:12px;padding:1px 8px;border-radius:999px;background:var(--code)}.r-supported .pill{background:var(--okbg);color:var(--ok)}
.r-contradicted .pill,.r-unresolved .pill,.r-uncited .pill{background:var(--badbg);color:var(--bad)}
.chain{padding-left:18px}.chain li{margin:6px 0}a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
.callout{background:var(--warnbg);color:var(--warn);padding:8px 12px;border-radius:8px}
.diff .add{color:var(--ok)}.diff .del{color:var(--bad)}.diff .hdr{color:var(--muted)}.diff span{display:block;white-space:pre}
"""

JS = """
document.addEventListener('click',function(e){var a=e.target.closest('[data-span]');if(!a)return;
var el=document.getElementById('span-'+a.getAttribute('data-span'));if(!el)return;e.preventDefault();
el.scrollIntoView({behavior:'smooth',block:'center'});el.classList.add('flash');setTimeout(function(){el.classList.remove('flash')},1400);});
"""


def render(rows: List[Dict[str, Any]], *, source: str = "") -> str:
    ok, errors = verify_ledger(rows)
    verdict = _verdict(rows)
    loc = _outputs(rows, "localize")
    rem = _outputs(rows, "remediate")
    spans = loc.get("spans") or []
    chain = loc.get("evidence_chain") or verdict.get("evidence_chain")
    chain_ids = {l.get("span_id") for l in (chain or {}).get("links") or []}
    run_id = rows[0]["run_id"] if rows else "?"
    head = rows[-1]["hash"] if rows else ""
    status = verdict.get("status") or "UNKNOWN"
    integrity = (
        f'<span class="badge integrity ok" title="{_e(head)}">Ledger verified · {len(rows)} entries · {_e(head[:12])}…</span>'
        if ok else f'<span class="badge integrity bad">Ledger FAILED verification: {_e("; ".join(errors[:3]))}</span>'
    )
    audit = (
        f"<span class='badge s-CLEAR'>auditor: grounded</span>" if verdict.get("auditor_ok")
        else f"<span class='badge s-REGRESSION'>auditor: {_e(verdict.get('auditor_notes') or 'not run')}</span>"
        if status != "CLEAR" else ""
    )
    diff = rem.get("unified_diff") or (verdict.get("remediation") or {}).get("diff") or ""
    target = rem.get("target") or (verdict.get("remediation") or {}).get("target")
    note = rem.get("note") or (verdict.get("remediation") or {}).get("note")
    corr = verdict.get("correlation") or {}
    store = corr.get("store")
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Seer Investigation Report</title><style>{CSS}</style></head><body><main>
<header class="head"><div><h1>Investigation {_e(run_id[:8])}</h1>
<div class="muted small">run {_e(run_id)}{' · store ' + _e(store) if store else ''}{' · ' + _e(source) if source else ''}</div></div>
<span class="badge s-{_e(status)}">{_e(status)}</span>{integrity}{audit}</header>
<section><h2>Verdict</h2><p class="root">{_e(verdict.get('root_cause') or verdict.get('reason') or '—')}</p>
<p class="muted">{_e(verdict.get('recommendation') or '')}</p></section>
<div class="grid">
<section><h2>Steps</h2>{_timeline(rows)}</section>
<section><h2>Evidence chain</h2>{_chain(chain)}</section>
</div>
<section><h2>Claims vs evidence</h2><div class="table-wrap">{_claims(verdict.get('claims') or [])}</div></section>
<section><h2>Primary trace <span class="muted small">{_e(verdict.get('primary_trace_id') or '')}</span></h2>{_span_tree(spans, chain_ids)}</section>
<section><h2>Remediation</h2>{f"<p>Target <code>{_e(target)}</code> — {_e(note)}</p>" if target or note else ""}{_diff(diff)}</section>
</main><script>{JS}</script></body></html>
"""


def write_report(ledger_path: str | Path, out_path: str | Path) -> Path:
    rows = load_ledger_file(ledger_path)
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(rows, source=str(ledger_path)), encoding="utf-8")
    return out


def write_report_rows(rows: List[Dict[str, Any]], out_path: str | Path) -> Path:
    out = Path(out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(render(rows), encoding="utf-8")
    return out
