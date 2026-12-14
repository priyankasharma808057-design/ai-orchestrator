"""Per-model token prices used for the cost meters.

These are estimates in USD per 1M tokens and drift as providers change prices, so
every value can be overridden in Settings ("pricing_overrides"). Local models cost 0.
Matching is by longest prefix of the model name, so "claude-sonnet-4-5-20250929"
picks up the "claude-sonnet-4" entry.
"""
from __future__ import annotations

from typing import Any

DEFAULT_PRICES: dict[str, tuple[float, float]] = {
    # model prefix: (input, output) USD per 1M tokens
    "claude-opus": (15.0, 75.0),
    "claude-sonnet": (3.0, 15.0),
    "claude-haiku": (1.0, 5.0),
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.5, 10.0),
    "gpt-4.1-mini": (0.40, 1.60),
    "gpt-4.1": (2.0, 8.0),
    "o4-mini": (1.10, 4.40),
    "gemini-2.5-pro": (1.25, 10.0),
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.0-flash": (0.10, 0.40),
    "deepseek-chat": (0.27, 1.10),
    "deepseek-reasoner": (0.55, 2.19),
}

FREE_PROVIDERS = {"ollama", "local", "watchdog"}
USD_TO_INR = 83.0  # display only; editable in Settings as "usd_to_inr"


def price_for(provider: str, model: str, overrides: dict[str, Any] | None = None) -> tuple[float, float] | None:
    if provider in FREE_PROVIDERS:
        return (0.0, 0.0)
    name = model.lower().split("/")[-1]  # openrouter: "anthropic/claude-sonnet-4" -> "claude-sonnet-4"
    table = dict(DEFAULT_PRICES)
    for key, value in (overrides or {}).items():
        if isinstance(value, (list, tuple)) and len(value) == 2:
            table[str(key).lower()] = (float(value[0]), float(value[1]))
    best = None
    for prefix, price in table.items():
        if name.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
            best = (prefix, price)
    return best[1] if best else None


def cost_usd(provider: str, model: str, input_tokens: int, output_tokens: int,
             overrides: dict[str, Any] | None = None) -> float:
    price = price_for(provider, model, overrides)
    if price is None:
        return 0.0
    return round((input_tokens * price[0] + output_tokens * price[1]) / 1_000_000, 6)
