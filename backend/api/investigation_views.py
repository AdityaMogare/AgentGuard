"""HTTP API for seer investigations and log import.

    POST /api/v1/investigations/              {"agent": "billing_agent", "minutes": 60}
    GET  /api/v1/investigations/              recent investigations
    GET  /api/v1/investigations/<run_id>/     verdict, claims, steps (?ledger=1 adds the ledger)
    GET  /api/v1/investigations/<run_id>/report/   the one-page HTML report
    GET  /api/v1/investigations/<run_id>/verify/   hash-chain integrity check
    POST /api/v1/logs/import/                 upload a CSV / JSON / JSON-lines log file

Investigations read the spans this backend stores (``AGENTGUARD_STORE`` defaults
to ``postgres`` during a run; set it to ``splunk`` to investigate Splunk instead) and run
synchronously: a few seconds at investigation scale.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from django.http import HttpResponse
from rest_framework import status
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from .agent_models import Investigation
from .authentication import JWTAuthentication, SDKKeyAuthentication
from .log_import import convert, read_records, summarize
from .permissions import HasScopeAgentsRead, HasScopeInvestigationsRun, HasScopeSpansWrite
from .span_service import SpanValidationError, upsert_span

logger = logging.getLogger("agentguard.investigations")

REPO = Path(__file__).resolve().parents[2]
MAX_MINUTES = 60 * 24 * 365
MAX_UPLOAD_BYTES = 20 * 1024 * 1024
AUTH = [c for c in [JWTAuthentication, SDKKeyAuthentication] if c]


# Investigations pick their store from the environment; this backend defaults it
# to its own database for the duration of a run, one run at a time.
_RUN_LOCK = threading.Lock()


@contextmanager
def _store_env():
    with _RUN_LOCK:
        if os.environ.get("AGENTGUARD_STORE", "").strip():
            yield
            return
        os.environ["AGENTGUARD_STORE"] = "postgres"
        try:
            yield
        finally:
            os.environ.pop("AGENTGUARD_STORE", None)


def _seer():
    """Import seer from the repo root."""
    if str(REPO) not in sys.path:
        sys.path.insert(0, str(REPO))
    from seer.fsm import InvestigationMachine
    from seer.ledger import verify_ledger
    from seer.report import render

    return InvestigationMachine, verify_ledger, render


def _truthy(value) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _summary(inv: Investigation) -> dict:
    return {
        "run_id": str(inv.run_id),
        "agent": inv.agent_name or None,
        "minutes": inv.minutes,
        "state": inv.state,
        "status": inv.status or None,
        "root_cause": inv.root_cause or None,
        "created_at": inv.created_at.isoformat() if inv.created_at else None,
        "report_url": f"/api/v1/investigations/{inv.run_id}/report/",
        "verify_url": f"/api/v1/investigations/{inv.run_id}/verify/",
    }


class InvestigationListCreateView(APIView):
    authentication_classes = AUTH
    parser_classes = [JSONParser, FormParser]

    def get_permissions(self):
        cls = HasScopeInvestigationsRun if self.request.method == "POST" else HasScopeAgentsRead
        return [cls()]

    def get(self, request):
        limit = min(max(int(request.query_params.get("limit", 50) or 50), 1), 200)
        qs = Investigation.objects.all()
        if request.query_params.get("agent"):
            qs = qs.filter(agent_name=request.query_params["agent"])
        return Response({"results": [_summary(i) for i in qs[:limit]]})

    def post(self, request):
        data = request.data if isinstance(request.data, dict) else {}
        agent = data.get("agent") or data.get("agent_name") or None
        if agent is not None and (not isinstance(agent, str) or len(agent) > 200):
            return Response({"error": "agent must be a string of at most 200 characters"}, status=400)
        try:
            minutes = int(data.get("minutes", 60))
        except (TypeError, ValueError):
            return Response({"error": "minutes must be an integer"}, status=400)
        if not 1 <= minutes <= MAX_MINUTES:
            return Response({"error": f"minutes must be between 1 and {MAX_MINUTES}"}, status=400)

        InvestigationMachine, _verify, _render = _seer()
        machine = InvestigationMachine()
        try:
            with _store_env():
                result = machine.run_to_completion(
                    agent_name=agent,
                    minutes=minutes,
                    remediate=not _truthy(data.get("no_remediate", False)),
                    remediations=None,
                    publish_hec=_truthy(data.get("publish_hec", False)),
                )
        except Exception as exc:  # store unreachable, bad Splunk config, ...
            logger.exception("investigation failed")
            return Response({"error": f"investigation failed: {exc}"}, status=status.HTTP_502_BAD_GATEWAY)

        ledger = result.pop("ledger", [])
        verdict = result.get("verdict") or {}
        inv = Investigation.objects.create(
            run_id=machine.run_id,
            agent_name=agent or "",
            minutes=minutes,
            state=result.get("state") or "",
            status=verdict.get("status") or "",
            root_cause=verdict.get("root_cause") or verdict.get("reason") or "",
            result=json.loads(json.dumps(result, default=str)),
            ledger=json.loads(json.dumps(ledger, default=str)),
        )
        return Response({**_summary(inv), **inv.result}, status=status.HTTP_201_CREATED)


class _InvestigationDetailBase(APIView):
    authentication_classes = AUTH
    permission_classes = [HasScopeAgentsRead]

    def _get(self, run_id):
        return Investigation.objects.filter(run_id=run_id).first()


class InvestigationDetailView(_InvestigationDetailBase):
    def get(self, request, run_id):
        inv = self._get(run_id)
        if inv is None:
            return Response({"error": "investigation not found"}, status=404)
        body = {**_summary(inv), **inv.result}
        if _truthy(request.query_params.get("ledger", "")):
            body["ledger"] = inv.ledger
        return Response(body)


class InvestigationReportView(_InvestigationDetailBase):
    def get(self, request, run_id):
        inv = self._get(run_id)
        if inv is None:
            return Response({"error": "investigation not found"}, status=404)
        _machine, _verify, render = _seer()
        return HttpResponse(render(inv.ledger, source=f"api run {inv.run_id}"), content_type="text/html; charset=utf-8")


class InvestigationVerifyView(_InvestigationDetailBase):
    def get(self, request, run_id):
        inv = self._get(run_id)
        if inv is None:
            return Response({"error": "investigation not found"}, status=404)
        _machine, verify_ledger, _render = _seer()
        ok, errors = verify_ledger(inv.ledger)
        return Response({
            "ok": ok,
            "entries": len(inv.ledger),
            "errors": errors,
            "head": inv.ledger[-1].get("hash") if inv.ledger else None,
            "run_id": str(inv.run_id),
        })


class LogImportView(APIView):
    """Upload logs from another system as ``file`` (multipart), or send
    ``{"records": [...]}`` as JSON. Options: ``agent_name``, ``format``,
    ``map`` (JSON object ours -> theirs, or ``ours=theirs,ours=theirs``),
    ``shift_to_now``, ``dry_run``, ``clear``."""

    authentication_classes = AUTH
    permission_classes = [HasScopeSpansWrite]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def post(self, request):
        data = request.data
        try:
            mapping = _parse_map(data.get("map"))
            upload = request.FILES.get("file")
            if upload is not None:
                if upload.size > MAX_UPLOAD_BYTES:
                    return Response({"error": f"file larger than {MAX_UPLOAD_BYTES // (1024 * 1024)} MB"}, status=413)
                text = upload.read().decode("utf-8-sig")
                records = read_records(text, data.get("format") or "auto")
            elif isinstance(data.get("records"), list):
                records = [r for r in data["records"] if isinstance(r, dict)]
            else:
                return Response({"error": "send a file as 'file' (multipart) or a JSON body with 'records'"}, status=400)
            result = convert(
                records, mapping, data.get("agent_name") or None,
                shift_to=time.time() if _truthy(data.get("shift_to_now", False)) else None,
            )
        except UnicodeDecodeError:
            return Response({"error": "file is not UTF-8 text"}, status=400)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=400)

        if not result.events:
            return Response({"error": f"nothing to import from {len(records)} records",
                             "skipped": result.skipped[:20]}, status=400)
        if _truthy(data.get("dry_run", False)):
            return Response({"dry_run": True, **summarize(result, len(records)), "events": result.events[:200]})

        if _truthy(data.get("clear", False)):
            from .agent_models import AgentRun

            AgentRun.objects.all().delete()
        rejected = []
        for event in result.events:
            try:
                upsert_span(event)
            except (ValueError, SpanValidationError) as exc:
                rejected.append(f"span {event.get('span_id')}: {exc}")
        body = summarize(result, len(records), rejected=len(rejected))
        body["rejected"] = rejected[:20]
        body["next"] = {
            "method": "POST",
            "url": "/api/v1/investigations/",
            "body": {"agent": body["agents"][0], "minutes": body["suggested_minutes"]},
        }
        return Response(body, status=status.HTTP_201_CREATED)


def _parse_map(raw):
    if raw in (None, ""):
        return {}
    if isinstance(raw, dict):
        return {str(k): str(v) for k, v in raw.items()}
    text = str(raw).strip()
    if text.startswith("{"):
        try:
            return {str(k): str(v) for k, v in json.loads(text).items()}
        except (ValueError, AttributeError):
            raise ValueError("map must be a JSON object or ours=theirs pairs")
    out = {}
    for item in text.split(","):
        ours, sep, theirs = item.partition("=")
        if not sep or not ours.strip() or not theirs.strip():
            raise ValueError(f"map expects ours=theirs, got {item.strip()!r}")
        out[ours.strip()] = theirs.strip()
    return out
