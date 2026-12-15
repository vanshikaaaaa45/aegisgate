"""Explicit model registry, parameter/context validation, and bounded metric labels."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Optional

PRICING_VERSION = "2026-12-v1"

_DEFAULT_PARAMS = ("temperature", "max_tokens", "top_p", "stop", "presence_penalty", "frequency_penalty")


@dataclass(frozen=True)
class ModelSpec:
    id: str
    provider: str
    input_price_per_1m: float
    output_price_per_1m: float
    context_window: int
    max_output_tokens: int
    supported_parameters: tuple[str, ...] = _DEFAULT_PARAMS
    streaming_support: bool = True
    enabled: bool = True
    price_source: str = "catalog_v1"
    price_known: bool = True
    tier: str = "fast"
    supports_json_mode: bool = True


MODEL_REGISTRY: dict[str, ModelSpec] = {
    "openai/gpt-oss-120b": ModelSpec(
        id="openai/gpt-oss-120b",
        provider="groq",
        input_price_per_1m=0.15,
        output_price_per_1m=0.60,
        context_window=131072,
        max_output_tokens=8192,
        streaming_support=True,
        enabled=True,
        price_source="catalog_v1",
        price_known=True,
        tier="flagship",
        supports_json_mode=True,
    ),
    "openai/gpt-oss-20b": ModelSpec(
        id="openai/gpt-oss-20b",
        provider="groq",
        input_price_per_1m=0.05,
        output_price_per_1m=0.20,
        context_window=131072,
        max_output_tokens=8192,
        streaming_support=True,
        enabled=True,
        price_source="catalog_v1",
        price_known=True,
        tier="fast",
        supports_json_mode=True,
    ),
    "gpt-4o-mini": ModelSpec(
        id="gpt-4o-mini",
        provider="openai",
        input_price_per_1m=0.15,
        output_price_per_1m=0.60,
        context_window=128000,
        max_output_tokens=16384,
        streaming_support=True,
        enabled=True,
        price_source="catalog_v1",
        price_known=True,
        tier="fast",
        supports_json_mode=True,
    ),
    "gpt-4o": ModelSpec(
        id="gpt-4o",
        provider="openai",
        input_price_per_1m=2.50,
        output_price_per_1m=10.00,
        context_window=128000,
        max_output_tokens=16384,
        streaming_support=True,
        enabled=True,
        price_source="catalog_v1",
        price_known=True,
        tier="flagship",
        supports_json_mode=True,
    ),
    "ollama/llama3.2": ModelSpec(
        id="ollama/llama3.2",
        provider="ollama",
        input_price_per_1m=0.0,
        output_price_per_1m=0.0,
        context_window=32768,
        max_output_tokens=4096,
        streaming_support=True,
        enabled=True,
        price_source="local_ollama_unpriced",
        price_known=False,
        tier="local",
        supports_json_mode=False,
    ),
}

ALLOWED_METRIC_MODELS = frozenset(MODEL_REGISTRY.keys()) | {"guardrail", "none"}
ALLOWED_METRIC_PROVIDERS = frozenset({"groq", "openai", "ollama", "semantic-cache", "aegis-guardrail", "none"})


def safe_metric_model_label(model_id: str) -> str:
    return model_id if model_id in ALLOWED_METRIC_MODELS else "other"


def safe_metric_provider_label(provider: str) -> str:
    return provider if provider in ALLOWED_METRIC_PROVIDERS else "other"


def allowed_model_ids(
    *,
    tenant: Optional[dict[str, Any]] = None,
    provider_overrides: Optional[dict[str, dict[str, Any]]] = None,
) -> list[str]:
    ids = [m.id for m in MODEL_REGISTRY.values() if m.enabled]
    for extra in _workspace_ollama_models(tenant=tenant, provider_overrides=provider_overrides):
        if extra not in ids:
            ids.append(extra)
    return ids


def _workspace_ollama_models(
    *,
    tenant: Optional[dict[str, Any]] = None,
    provider_overrides: Optional[dict[str, dict[str, Any]]] = None,
) -> set[str]:
    found: set[str] = set()
    ov = (provider_overrides or {}).get("ollama") or {}
    if not ov.get("disabled"):
        for m in ov.get("registered_models") or []:
            if isinstance(m, str) and m.startswith("ollama/"):
                found.add(m)
    if tenant:
        for field in ("primary_model", "fallback_model"):
            val = tenant.get(field)
            if isinstance(val, str) and val.startswith("ollama/"):
                found.add(val)
        for val in tenant.get("fallback_chain") or []:
            if isinstance(val, str) and val.startswith("ollama/"):
                found.add(val)
    return found


def resolve_model_spec(
    model_id: str,
    *,
    tenant: Optional[dict[str, Any]] = None,
    provider_overrides: Optional[dict[str, dict[str, Any]]] = None,
) -> Optional[ModelSpec]:
    """Return ModelSpec if model_id is enabled in registry or registered for workspace Ollama."""
    spec = MODEL_REGISTRY.get(model_id)
    if spec is not None:
        return spec if spec.enabled else None
    if model_id.startswith("ollama/"):
        if model_id in _workspace_ollama_models(tenant=tenant, provider_overrides=provider_overrides):
            return ModelSpec(
                id=model_id,
                provider="ollama",
                input_price_per_1m=0.0,
                output_price_per_1m=0.0,
                context_window=32768,
                max_output_tokens=4096,
                streaming_support=True,
                enabled=True,
                price_source="local_ollama_unpriced",
                price_known=False,
                tier="local",
                supports_json_mode=False,
            )
    return None


def validate_model_request(
    *,
    requested_model: str,
    est_prompt_tokens: int,
    max_tokens: int,
    stream: bool,
    extra_params: Optional[dict[str, Any]] = None,
    tenant: Optional[dict[str, Any]] = None,
    provider_overrides: Optional[dict[str, dict[str, Any]]] = None,
) -> Optional[ModelSpec]:
    """Validate requested model, max_tokens, context window, and streaming support.

    Returns the resolved ModelSpec for explicit models, or None when requested_model == 'auto'.
    Raises ValueError with a descriptive message (suitable for HTTP 400) on invalid input.
    """
    allowed = allowed_model_ids(tenant=tenant, provider_overrides=provider_overrides)
    if not requested_model or requested_model == "auto":
        # Validate against candidate policy models when 'auto' is used
        candidates = []
        if tenant:
            for m in (tenant.get("fallback_chain") or [tenant.get("primary_model"), tenant.get("fallback_model")]):
                if m and m not in candidates:
                    candidates.append(m)
        specs = [
            resolve_model_spec(m, tenant=tenant, provider_overrides=provider_overrides)
            for m in candidates
        ]
        valid_specs = [s for s in specs if s is not None]
        if valid_specs:
            max_out_cap = max(s.max_output_tokens for s in valid_specs)
            max_ctx_cap = max(s.context_window for s in valid_specs)
            if max_tokens > max_out_cap:
                raise ValueError(
                    f"max_tokens ({max_tokens}) exceeds maximum supported output tokens ({max_out_cap}) for policy models"
                )
            if est_prompt_tokens + max_tokens > max_ctx_cap:
                raise ValueError(
                    f"Estimated context ({est_prompt_tokens} prompt + {max_tokens} max_tokens) exceeds context window ({max_ctx_cap})"
                )
        return None

    spec = resolve_model_spec(requested_model, tenant=tenant, provider_overrides=provider_overrides)
    if spec is None:
        raise ValueError(
            f"Unknown or disabled model '{requested_model}'. Allowed models: {', '.join(allowed)}"
        )
    if max_tokens > spec.max_output_tokens:
        raise ValueError(
            f"max_tokens ({max_tokens}) exceeds {spec.id} limit of {spec.max_output_tokens}"
        )
    if est_prompt_tokens + max_tokens > spec.context_window:
        raise ValueError(
            f"Estimated context ({est_prompt_tokens} + {max_tokens}) exceeds {spec.id} context window of {spec.context_window}"
        )
    if stream and not spec.streaming_support:
        raise ValueError(f"Model '{spec.id}' does not support streaming")
    if extra_params:
        for k, v in extra_params.items():
            if v is not None and k not in spec.supported_parameters:
                raise ValueError(f"Parameter '{k}' is not supported by model '{spec.id}'")
    return spec
