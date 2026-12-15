"""Prometheus metrics instrumentation for AegisGate (strictly bounded label cardinality)."""

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest

from app.model_registry import safe_metric_model_label, safe_metric_provider_label

REQUESTS_TOTAL = Counter(
    "aegisgate_requests_total",
    "Total LLM gateway requests processed",
    ["provider", "model", "status"],
)
PROVIDER_ERRORS_TOTAL = Counter(
    "aegisgate_provider_errors_total",
    "Total upstream provider errors by error class",
    ["provider", "model", "error_class"],
)
BUDGET_REJECTIONS_TOTAL = Counter(
    "aegisgate_budget_rejections_total",
    "Total requests rejected due to daily USD budget or concurrent reservation limits",
    ["reason"],
)
TOKENS_TOTAL = Counter(
    "aegisgate_tokens_total",
    "Total tokens processed by provider, model, and direction",
    ["provider", "model", "direction"],
)
COST_USD_TOTAL = Counter(
    "aegisgate_cost_usd_total",
    "Total USD cost recorded by provider, model, and cost type",
    ["provider", "model", "cost_type"],
)
CACHE_HITS_TOTAL = Counter(
    "aegisgate_cache_hits_total",
    "Total semantic cache hits",
)
GUARDRAIL_EVENTS_TOTAL = Counter(
    "aegisgate_guardrail_events_total",
    "Total prompt-injection blocks and PII redactions",
    ["action"],
)
FALLBACKS_TOTAL = Counter(
    "aegisgate_fallbacks_total",
    "Total automatic provider fallbacks triggered",
)
CIRCUIT_REDIS_FALLBACK_TOTAL = Counter(
    "aegisgate_circuit_redis_fallback_total",
    "Total times circuit breaker fell back to local in-memory state due to Redis unavailability",
)
CIRCUIT_STATE_GAUGE = Gauge(
    "aegisgate_circuit_state",
    "Current circuit breaker state (0=CLOSED, 1=OPEN, 2=HALF_OPEN)",
    ["provider", "model"],
)
ACTIVE_REQUESTS_GAUGE = Gauge(
    "aegisgate_active_requests",
    "Number of currently active in-flight gateway requests",
)
REQUEST_LATENCY_MS = Histogram(
    "aegisgate_request_latency_ms",
    "Gateway request latency in milliseconds",
    buckets=(5, 15, 50, 150, 500, 1500, 5000, 15000),
)

_ALLOWED_ERROR_CLASSES = frozenset({
    "client_error_4xx",
    "auth_error",
    "model_not_found",
    "rate_limited",
    "timeout_ambiguous",
    "connect_error",
    "upstream_error",
    "provider_disabled",
    "provider_unconfigured",
    "incompatible_model",
    "circuit_open",
})


def record_request_metric(provider: str, model: str, status: str) -> None:
    REQUESTS_TOTAL.labels(
        provider=safe_metric_provider_label(provider),
        model=safe_metric_model_label(model),
        status=status if status in ("success", "error", "blocked") else "other",
    ).inc()


def record_provider_error_metric(provider: str, model: str, error_class: str) -> None:
    cls = error_class if error_class in _ALLOWED_ERROR_CLASSES else "other"
    PROVIDER_ERRORS_TOTAL.labels(
        provider=safe_metric_provider_label(provider),
        model=safe_metric_model_label(model),
        error_class=cls,
    ).inc()


def record_tokens_and_cost_metric(
    provider: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    estimated_cost: float,
    actual_cost: float,
) -> None:
    p = safe_metric_provider_label(provider)
    m = safe_metric_model_label(model)
    if prompt_tokens > 0:
        TOKENS_TOTAL.labels(provider=p, model=m, direction="input").inc(prompt_tokens)
    if completion_tokens > 0:
        TOKENS_TOTAL.labels(provider=p, model=m, direction="output").inc(completion_tokens)
    if estimated_cost > 0:
        COST_USD_TOTAL.labels(provider=p, model=m, cost_type="estimated").inc(estimated_cost)
    if actual_cost > 0:
        COST_USD_TOTAL.labels(provider=p, model=m, cost_type="actual").inc(actual_cost)


def set_circuit_state_metric(provider: str, model: str, state: str) -> None:
    val = {"CLOSED": 0, "OPEN": 1, "HALF_OPEN": 2, "HALF_OPEN_PROBE": 2}.get(state, 0)
    CIRCUIT_STATE_GAUGE.labels(
        provider=safe_metric_provider_label(provider),
        model=safe_metric_model_label(model),
    ).set(val)


def metrics_payload() -> tuple[bytes, str]:
    return generate_latest(), CONTENT_TYPE_LATEST
