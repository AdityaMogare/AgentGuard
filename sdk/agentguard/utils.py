"""Token and cost helpers for LLM spans.

Costs are only computed for models with a known price (USD per 1M tokens).
Unknown models record 0.0 rather than a guess; add or override prices with
``AGENTGUARD_MODEL_PRICING='{"my-model": [input, output]}'``.
"""
import json
import os
from typing import Dict, Optional, Tuple

try:
    import tiktoken
except ImportError:
    tiktoken = None

MODEL_PRICING: Dict[str, Tuple[float, float]] = {
    "gpt-4o-mini": (0.150, 0.600),
    "gpt-4o": (2.500, 10.000),
    "gpt-3.5-turbo": (0.500, 1.500),
}


def _pricing() -> Dict[str, Tuple[float, float]]:
    table = dict(MODEL_PRICING)
    raw = os.environ.get("AGENTGUARD_MODEL_PRICING", "").strip()
    if raw:
        try:
            table.update({k: (float(v[0]), float(v[1])) for k, v in json.loads(raw).items()})
        except (ValueError, TypeError, KeyError, IndexError):
            pass
    return table


def count_tokens(text: str, model_name: Optional[str] = None) -> int:
    """Token count (tiktoken cl100k when installed, else ~4 chars/token)."""
    if not text:
        return 0
    if tiktoken:
        try:
            encoding = tiktoken.get_encoding("cl100k_base")
            return len(encoding.encode(text))
        except Exception:
            pass
    return max(1, int(len(text) / 4.0))


def price_for(model_name: Optional[str]) -> Optional[Tuple[float, float]]:
    if not model_name:
        return None
    table = _pricing()
    name = model_name.lower()
    if name in table:
        return table[name]
    # longest key contained in the name (gpt-4o-mini before gpt-4o)
    for key in sorted(table, key=len, reverse=True):
        if key in name:
            return table[key]
    return None


def calculate_cost(prompt_tokens: int, completion_tokens: int, model_name: Optional[str]) -> float:
    price = price_for(model_name)
    if price is None:
        return 0.0
    input_price, output_price = price
    return ((prompt_tokens * input_price) + (completion_tokens * output_price)) / 1_000_000.0
