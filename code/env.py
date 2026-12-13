"""Project .env loader for GEMINI_API_KEY and model settings (never prints or logs secret values)."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv

_ENV_LOADED = False
_ROOT_PATH = Path(__file__).resolve().parents[1]


def load_project_env(*, force: bool = False) -> None:
    """Load GEMINI_API_KEY and optional settings from workspace or parent .env without overriding shell env."""
    global _ENV_LOADED
    if _ENV_LOADED and not force:
        return

    root = _ROOT_PATH
    candidates = (
        root / ".env",
        root / "code" / ".env",
        root.parent / ".env",
    )
    for candidate in candidates:
        if candidate.is_file():
            load_dotenv(dotenv_path=candidate, override=False)

    # Keep GOOGLE_API_KEY unbound if GEMINI_API_KEY is already populated (google-genai reads GEMINI_API_KEY natively).
    _ENV_LOADED = True


def estimate_call_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cached_input_tokens: int = 0,
) -> float | None:
    """Compute estimated USD cost when ORCHESTRATE_MODEL_PRICES JSON defines per-million-token rates."""
    load_project_env()
    raw_prices = os.environ.get("ORCHESTRATE_MODEL_PRICES", "").strip()
    if not raw_prices:
        return None
    try:
        price_map: dict[str, Any] = json.loads(raw_prices)
    except ValueError:
        return None
    rates = price_map.get(model)
    if not isinstance(rates, dict):
        return None
    try:
        in_rate = float(rates["input"])
        out_rate = float(rates["output"])
        cached_rate = float(rates.get("cached_input", in_rate))
    except (KeyError, TypeError, ValueError):
        return None
    uncached = max(0, input_tokens - cached_input_tokens)
    cost = (uncached * in_rate + cached_input_tokens * cached_rate + output_tokens * out_rate) / 1_000_000.0
    return round(cost, 8)
