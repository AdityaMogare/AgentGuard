"""Optional LLM backend for seer's writer/auditor — provider-agnostic, off by default.

Enable with ``AGENTGUARD_SEER_LLM=1`` plus a key:

  AGENTGUARD_SEER_PROVIDER   anthropic | openai   (default: whichever key is set,
                                                    Anthropic first)
  AGENTGUARD_SEER_MODEL      model id (default per provider, see DEFAULT_MODELS)
  ANTHROPIC_API_KEY / OPENAI_API_KEY

Calls go over plain HTTPS with ``requests`` (no SDK dependency). Any failure
returns None and the deterministic scaffold stands; the claim auditor checks
whatever an LLM writes, so enrichment can never add unchecked facts.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, Optional

import requests

DEFAULT_MODELS = {
    "anthropic": "claude-sonnet-5-5",
    "openai": "gpt-4o-mini",
}
TIMEOUT_S = 30


def enabled() -> bool:
    return os.environ.get("AGENTGUARD_SEER_LLM", "0").strip() == "1" and provider() is not None


def provider() -> Optional[str]:
    explicit = os.environ.get("AGENTGUARD_SEER_PROVIDER", "").strip().lower()
    if explicit in DEFAULT_MODELS:
        return explicit if _key(explicit) else None
    for name in ("anthropic", "openai"):
        if _key(name):
            return name
    return None


def _key(name: str) -> str:
    return os.environ.get({"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}[name], "").strip()


def model_for(name: str, override: Optional[str] = None) -> str:
    return override or os.environ.get("AGENTGUARD_SEER_MODEL", "").strip() or DEFAULT_MODELS[name]


def complete_json(prompt: str, *, model: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Ask the configured model for a JSON object. Returns None on any failure."""
    name = provider()
    if not enabled() or name is None:
        return None
    use_model = model_for(name, model)
    try:
        if name == "anthropic":
            resp = requests.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": _key(name),
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": use_model,
                    "max_tokens": 1024,
                    "system": "Respond with a single JSON object and nothing else.",
                    "messages": [{"role": "user", "content": prompt}],
                },
                timeout=TIMEOUT_S,
            )
            resp.raise_for_status()
            text = "".join(b.get("text", "") for b in resp.json().get("content", []) if b.get("type") == "text")
        else:
            resp = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {_key(name)}", "Content-Type": "application/json"},
                json={
                    "model": use_model,
                    "messages": [{"role": "user", "content": prompt}],
                    "temperature": 0,
                    "response_format": {"type": "json_object"},
                },
                timeout=TIMEOUT_S,
            )
            resp.raise_for_status()
            text = resp.json()["choices"][0]["message"]["content"] or "{}"
        data = json.loads(_strip_fence(text))
        if not isinstance(data, dict):
            return None
        data["model"] = f"{name}:{use_model}"
        return data
    except Exception:
        return None


def _strip_fence(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        t = t.rsplit("```", 1)[0]
    return t.strip()
