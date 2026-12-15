"""Token estimation, model capability registry, and per-model cost calculation for AegisGate."""

from __future__ import annotations

import math
from typing import Any

from app.model_registry import MODEL_REGISTRY, PRICING_VERSION, resolve_model_spec

MODEL_PRICING_PER_1M: dict[str, tuple[float, float]] = {
    m.id: (m.input_price_per_1m, m.output_price_per_1m) for m in MODEL_REGISTRY.values()
}

MODEL_CAPABILITIES: dict[str, dict[str, Any]] = {
    m.id: {
        "id": m.id,
        "provider": m.provider,
        "context_window": m.context_window,
        "max_output_tokens": m.max_output_tokens,
        "supports_streaming": m.streaming_support,
        "supports_json_mode": m.supports_json_mode,
        "tier": m.tier,
        "price_known": m.price_known,
        "price_source": m.price_source,
    }
    for m in MODEL_REGISTRY.values()
}


def list_model_catalog() -> list[dict[str, Any]]:
    catalog = []
    for model_id, meta in MODEL_CAPABILITIES.items():
        in_rate, out_rate = MODEL_PRICING_PER_1M.get(model_id, (0.0, 0.0))
        catalog.append({
            **meta,
            "input_usd_per_1m": in_rate,
            "output_usd_per_1m": out_rate,
            "pricing_version": PRICING_VERSION,
        })
    return catalog


def estimate_tokens(text: str) -> int:
    cleaned = (text or "").strip()
    if not cleaned:
        return 0
    return max(1, math.ceil(len(cleaned) / 4))


def calculate_cost_usd(model: str, prompt_tokens: int, completion_tokens: int) -> float:
    if model.startswith("ollama/"):
        return 0.0
    spec = resolve_model_spec(model)
    if spec is None:
        raise ValueError(f"Cannot calculate cost for unknown model '{model}'")
    cost = (
        (prompt_tokens / 1_000_000.0) * spec.input_price_per_1m
        + (completion_tokens / 1_000_000.0) * spec.output_price_per_1m
    )
    return round(cost, 8)
