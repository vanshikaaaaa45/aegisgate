"""Multi-provider LLM router with model registry, error classification, attempt log, and Redis circuit breaker."""

from __future__ import annotations

import asyncio
import json as _json
import random
import time
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

import httpx

from app.circuit_breaker import SharedCircuitBreaker
from app.config import Settings, get_settings
from app.metrics import record_provider_error_metric, set_circuit_state_metric
from app.model_registry import PRICING_VERSION, resolve_model_spec
from app.pricing import calculate_cost_usd, estimate_tokens
from app.url_guard import build_safe_async_client

_COMPLEX_KEYWORDS = ("architect", "analyze", "compare", "debug", "refactor", "design", "explain in depth")
_SUMMARIZE_KEYWORDS = ("summarize", "summary", "tldr", "tl;dr", "bullet points", "condense", "briefly")
_CODING_KEYWORDS = ("code", "python", "sql", "javascript", "typescript", "function", "bug", "debug", "refactor", "stack trace", "regex")
_REASONING_KEYWORDS = ("architect", "analyze", "compare", "design", "prove", "tradeoff", "explain in depth", "step by step")
_MAX_RETRY_AFTER_WAIT = 2.0


def classify_task(prompt_text: str) -> str:
    """Classify prompt intent into a routing task category."""
    low = (prompt_text or "").lower()
    if any(k in low for k in _CODING_KEYWORDS):
        return "coding"
    if any(k in low for k in _REASONING_KEYWORDS) or len(low) > 500:
        return "reasoning"
    if any(k in low for k in _SUMMARIZE_KEYWORDS):
        return "summarization"
    return "general"


class ProviderUnavailableError(RuntimeError):
    """Raised when no configured or reachable upstream LLM provider can serve the request."""


class NonRetryableProviderError(RuntimeError):
    """Raised on upstream 400/422 validation errors that should not retry or trip circuits."""


class ProviderAuthError(RuntimeError):
    """Raised on upstream 401/403 credential errors; allows fallback to another provider."""


class ProviderModelNotFoundError(RuntimeError):
    """Raised on upstream 404 model unavailable errors; allows fallback."""


class ProviderRateLimitError(RuntimeError):
    """Raised on upstream 429 rate limits."""

    def __init__(self, message: str, retry_after: Optional[float] = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ProviderTimeoutAmbiguousError(RuntimeError):
    """Raised when an upstream request times out after being sent (possible duplicate charge)."""


def _parse_retry_after(header_val: Optional[str]) -> Optional[float]:
    if not header_val:
        return None
    try:
        val = float(header_val.strip())
        return val if val >= 0 else None
    except ValueError:
        return None


class ProviderRouter:
    """Routes prompts by policy/fallback chain and fails over with classified error handling."""

    def __init__(
        self,
        settings: Optional[Settings] = None,
        transport_fn: Optional[Callable[[str, str, list[dict[str, Any]], float, int], Awaitable[dict[str, Any]]]] = None,
        circuit_breaker: Optional[SharedCircuitBreaker] = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._transport_fn = transport_fn
        self._cb = circuit_breaker or SharedCircuitBreaker(redis_url=self._settings.redis_url)
        self._last_tests: dict[str, dict[str, Any]] = {}
        self._latency_ema_ms: dict[tuple[str, str, str], float] = {}

    def record_model_latency(self, workspace_id: str, provider: str, model_id: str, latency_ms: float) -> None:
        key = (workspace_id or "global", provider, model_id)
        prev = self._latency_ema_ms.get(key)
        val = max(0.0, float(latency_ms))
        self._latency_ema_ms[key] = round(val if prev is None else (0.7 * prev + 0.3 * val), 2)

    def get_model_latency_ms(self, workspace_id: str, provider: str, model_id: str) -> Optional[float]:
        return self._latency_ema_ms.get((workspace_id or "global", provider, model_id))

    def get_provider_for_model(
        self,
        model: str,
        *,
        tenant: Optional[dict[str, Any]] = None,
        provider_overrides: Optional[dict[str, dict[str, Any]]] = None,
    ) -> str:
        spec = resolve_model_spec(model, tenant=tenant, provider_overrides=provider_overrides)
        if spec is None:
            raise NonRetryableProviderError(f"Unknown or disabled model '{model}'")
        return spec.provider

    def select_candidate_models(
        self,
        *,
        tenant: dict[str, Any],
        requested_model: str,
        prompt_text: str,
        provider_overrides: Optional[dict[str, dict[str, Any]]] = None,
        weight_roll: Optional[float] = None,
    ) -> tuple[list[str], str]:
        ws_id = str(tenant.get("workspace_id") or "global")
        primary = tenant.get("primary_model") or self._settings.default_primary_model
        fallback = tenant.get("fallback_model") or self._settings.default_fast_model
        chain = [m for m in (tenant.get("fallback_chain") or []) if isinstance(m, str) and m.strip()]
        mode = (tenant.get("routing_mode") or "auto").lower()
        weights: dict[str, float] = {
            str(k): float(v)
            for k, v in (tenant.get("routing_weights") or {}).items()
            if isinstance(v, (int, float)) and float(v) > 0
        }
        rules: dict[str, str] = {
            str(k).lower(): str(v).strip()
            for k, v in (tenant.get("routing_rules") or {}).items()
            if isinstance(v, str) and v.strip()
        }

        def _base_pool() -> list[str]:
            items = chain if chain else [primary, fallback]
            if primary and primary not in items:
                items = [primary, *items]
            if fallback and fallback not in items:
                items = [*items, fallback]
            for wm in weights:
                if wm not in items:
                    items.append(wm)
            return list(dict.fromkeys(m for m in items if m))

        def _health_rank(model_id: str) -> int:
            spec = resolve_model_spec(model_id, tenant=tenant, provider_overrides=provider_overrides)
            if spec is None:
                return 3
            st = self._cb.get_state(f"{ws_id}:{spec.provider}:{spec.id}")
            return 0 if st == "CLOSED" else (1 if st == "HALF_OPEN" else 2)

        def _cost_per_1m(model_id: str) -> float:
            spec = resolve_model_spec(model_id, tenant=tenant, provider_overrides=provider_overrides)
            if spec is None:
                return 1e9
            return float(spec.input_price_per_1m) + float(spec.output_price_per_1m)

        def _latency_ms(model_id: str) -> float:
            spec = resolve_model_spec(model_id, tenant=tenant, provider_overrides=provider_overrides)
            if spec is None:
                return 1e9
            obs = self.get_model_latency_ms(ws_id, spec.provider, spec.id)
            if obs is not None:
                return obs
            # Unmeasured tie-breaker: prefer faster/smaller models over heavy ones
            return 500.0 + _cost_per_1m(model_id)

        if requested_model and requested_model != "auto":
            rest = chain if chain else [fallback, primary]
            candidates = [requested_model, *rest]
            reason = f"explicit:{requested_model}"
        elif mode == "weighted" and weights:
            pool = _base_pool()
            healthy = [m for m in pool if _health_rank(m) < 2] or pool
            weighted_pool = [m for m in healthy if m in weights] or healthy
            total_w = sum(weights.get(m, 1.0) for m in weighted_pool)
            roll = (weight_roll if weight_roll is not None else random.random()) * total_w
            acc = 0.0
            picked = weighted_pool[0]
            for m in weighted_pool:
                acc += weights.get(m, 1.0)
                if roll <= acc:
                    picked = m
                    break
            candidates = [picked, *[m for m in pool if m != picked]]
            reason = f"policy:weighted:{picked}"
        elif mode == "task":
            task = classify_task(prompt_text)
            pool = _base_pool()
            rule_model = rules.get(task)
            if rule_model:
                candidates = [rule_model, *[m for m in pool if m != rule_model]]
                reason = f"policy:task:{task}:rule"
            elif task in ("coding", "reasoning"):
                candidates = [primary, fallback, *pool]
                reason = f"policy:task:{task}:capable"
            else:
                candidates = [fallback, primary, *pool]
                reason = f"policy:task:{task}:efficient"
            candidates = sorted(list(dict.fromkeys(candidates)), key=lambda m: 0 if _health_rank(m) < 2 else 1)
        elif mode == "latency":
            pool = _base_pool()
            candidates = sorted(pool, key=lambda m: (_health_rank(m), _latency_ms(m)))
            reason = "policy:latency"
        elif mode == "cost":
            pool = _base_pool()
            candidates = sorted(pool, key=lambda m: (_health_rank(m), _cost_per_1m(m)))
            reason = "policy:cost"
        elif chain:
            candidates = sorted(list(chain), key=lambda m: 0 if _health_rank(m) < 2 else 1)
            reason = f"policy:{mode}:chain"
        elif mode == "quality":
            pool = _base_pool()
            candidates = sorted([primary, fallback, *pool], key=lambda m: 0 if _health_rank(m) < 2 else 1)
            reason = "policy:quality"
        else:
            is_complex = len(prompt_text) > 180 or any(k in prompt_text.lower() for k in _COMPLEX_KEYWORDS)
            raw = [primary, fallback] if is_complex else [fallback, primary]
            candidates = sorted(raw, key=lambda m: 0 if _health_rank(m) < 2 else 1)
            reason = f"policy:auto:{'complex' if is_complex else 'fast'}"

        return list(dict.fromkeys(m for m in candidates if m)), reason

    def explain_routing(
        self,
        *,
        tenant: dict[str, Any],
        requested_model: str,
        prompt_text: str,
        provider_overrides: Optional[dict[str, dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """Return an explainable breakdown of candidate ordering, task, cost, latency, and circuit health."""
        ws_id = str(tenant.get("workspace_id") or "global")
        candidates, reason = self.select_candidate_models(
            tenant=tenant,
            requested_model=requested_model,
            prompt_text=prompt_text,
            provider_overrides=provider_overrides,
        )
        details: list[dict[str, Any]] = []
        for idx, mid in enumerate(candidates):
            spec = resolve_model_spec(mid, tenant=tenant, provider_overrides=provider_overrides)
            if spec is None:
                details.append({"rank": idx + 1, "model_id": mid, "registered": False})
                continue
            circuit_key = f"{ws_id}:{spec.provider}:{spec.id}"
            details.append(
                {
                    "rank": idx + 1,
                    "model_id": spec.id,
                    "provider": spec.provider,
                    "registered": True,
                    "circuit_state": self._cb.get_state(circuit_key),
                    "observed_latency_ms": self.get_model_latency_ms(ws_id, spec.provider, spec.id),
                    "blended_cost_per_1m_usd": round(float(spec.input_price_per_1m) + float(spec.output_price_per_1m), 6),
                    "weight": (tenant.get("routing_weights") or {}).get(spec.id),
                }
            )
        return {
            "selected_model": candidates[0] if candidates else None,
            "routing_mode": tenant.get("routing_mode") or "auto",
            "task_classification": classify_task(prompt_text),
            "routing_reason": reason,
            "candidates": details,
        }

    def _resolve_credentials(
        self, provider: str, provider_overrides: Optional[dict[str, dict[str, Any]]] = None
    ) -> tuple[str, str]:
        ov = (provider_overrides or {}).get(provider) or {}
        if ov.get("disabled"):
            raise ProviderUnavailableError(f"Provider '{provider}' is disabled for this workspace")
        # The operator's global key is only ever sent to the official endpoint. A workspace
        # that overrides base_url must supply its own key.
        custom_url = ov.get("base_url") or ""
        own_key = ov.get("api_key") or ""
        if provider == "groq":
            key = own_key if custom_url else (own_key or self._settings.groq_api_key)
            return key.strip(), (custom_url or "https://api.groq.com/openai/v1").rstrip("/")
        if provider == "openai":
            key = own_key if custom_url else (own_key or self._settings.openai_api_key)
            return key.strip(), (custom_url or "https://api.openai.com/v1").rstrip("/")
        if provider == "ollama":
            return "", (ov.get("base_url") or self._settings.ollama_base_url).rstrip("/")
        return "", ""

    def _check_candidate_compatibility(
        self,
        *,
        model: str,
        est_prompt_tokens: int,
        max_tokens: int,
        stream: bool,
        tenant: dict[str, Any],
        provider_overrides: Optional[dict[str, dict[str, Any]]],
    ) -> tuple[Optional[str], Optional[str], Optional[str]]:
        """Return (provider, skip_error_class, skip_reason) if candidate should be skipped."""
        spec = resolve_model_spec(model, tenant=tenant, provider_overrides=provider_overrides)
        if spec is None:
            return None, "incompatible_model", f"Model '{model}' is not enabled in registry"
        if stream and not spec.streaming_support:
            return spec.provider, "incompatible_model", f"Model '{model}' does not support streaming"
        if max_tokens > spec.max_output_tokens or (est_prompt_tokens + max_tokens) > spec.context_window:
            return spec.provider, "incompatible_model", f"Request exceeds '{model}' context/output limits"

        ov = (provider_overrides or {}).get(spec.provider) or {}
        if ov.get("disabled"):
            return spec.provider, "provider_disabled", f"Provider '{spec.provider}' is disabled for this workspace"

        if self._transport_fn is None and not self._settings.allow_dev_mock_mode:
            key, _ = self._resolve_credentials(spec.provider, provider_overrides)
            if spec.provider in ("groq", "openai") and not key:
                return spec.provider, "provider_unconfigured", f"Provider '{spec.provider}' is not configured (missing API key)"
        return spec.provider, None, None

    @staticmethod
    def _raise_for_http_status(provider: str, resp: httpx.Response) -> None:
        code = resp.status_code
        if 300 <= code < 400:
            raise NonRetryableProviderError(f"{provider} returned redirect ({code}); redirects disabled")
        if code in (400, 422):
            raise NonRetryableProviderError(f"{provider} rejected request ({code}): {resp.text[:240]}")
        if code in (401, 403):
            raise ProviderAuthError(f"{provider} authentication/authorization failed ({code})")
        if code == 404:
            raise ProviderModelNotFoundError(f"{provider} model not found ({code})")
        if code == 429:
            ra = _parse_retry_after(resp.headers.get("retry-after"))
            raise ProviderRateLimitError(f"{provider} rate limited (429)", retry_after=ra)
        if code >= 500:
            raise RuntimeError(f"{provider} upstream server error ({code})")
        resp.raise_for_status()

    async def _call_upstream(
        self,
        provider: str,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float,
        max_tokens: int,
        extra_params: Optional[dict[str, Any]] = None,
        provider_overrides: Optional[dict[str, dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        if self._transport_fn is not None:
            return await self._transport_fn(provider, model, messages, temperature, max_tokens)

        prompt_joined = "\n".join(str(m.get("content", "")) for m in messages)
        key, base_url = self._resolve_credentials(provider, provider_overrides)
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        for k in ("top_p", "stop", "presence_penalty", "frequency_penalty"):
            if extra_params and extra_params.get(k) is not None:
                body[k] = extra_params[k]

        if provider in ("groq", "openai") and key:
            try:
                async with build_safe_async_client(
                    base_url, allow_private=self._settings.private_provider_urls_allowed(), timeout=25.0
                ) as client:
                    resp = await client.post(
                        f"{base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {key}"},
                        json=body,
                    )
            except httpx.ConnectTimeout as exc:
                raise ConnectionError(f"{provider} connect timeout: {exc}") from exc
            except httpx.TimeoutException as exc:
                raise ProviderTimeoutAmbiguousError(f"{provider} timed out after request was sent: {exc}") from exc
            self._raise_for_http_status(provider, resp)
            data = resp.json()
            usage = data.get("usage") or {}
            content = data["choices"][0]["message"]["content"]
            estimated = not (usage.get("prompt_tokens") and usage.get("completion_tokens"))
            return {
                "content": content,
                "prompt_tokens": int(usage.get("prompt_tokens") or estimate_tokens(prompt_joined)),
                "completion_tokens": int(usage.get("completion_tokens") or estimate_tokens(content)),
                "usage_estimated": estimated,
                "provider": provider,
            }

        if provider == "ollama":
            try:
                async with build_safe_async_client(
                    base_url, allow_private=self._settings.private_provider_urls_allowed(), timeout=30.0
                ) as client:
                    resp = await client.post(
                        f"{base_url}/api/chat",
                        json={"model": model.removeprefix("ollama/"), "messages": messages, "stream": False},
                    )
            except httpx.ConnectTimeout as exc:
                raise ConnectionError(f"ollama connect timeout: {exc}") from exc
            except httpx.TimeoutException as exc:
                raise ProviderTimeoutAmbiguousError(f"ollama timed out after request was sent: {exc}") from exc
            self._raise_for_http_status("ollama", resp)
            data = resp.json()
            content = data.get("message", {}).get("content", "")
            return {
                "content": content,
                "prompt_tokens": int(data.get("prompt_eval_count") or estimate_tokens(prompt_joined)),
                "completion_tokens": int(data.get("eval_count") or estimate_tokens(content)),
                "usage_estimated": not (data.get("prompt_eval_count") and data.get("eval_count")),
                "provider": "ollama",
            }

        if self._settings.allow_dev_mock_mode:
            user_last = next((str(m.get("content", "")) for m in reversed(messages) if m.get("role") == "user"), "")
            content = f"[AegisGate dev-mock · model={model}] {user_last[:160]}"
            return {
                "content": content,
                "prompt_tokens": estimate_tokens(prompt_joined),
                "completion_tokens": estimate_tokens(content),
                "provider": f"{provider}-dev-mock",
                "is_mock": True,
            }

        raise ProviderUnavailableError(
            f"Provider '{provider}' is not configured (missing API key or unreachable endpoint) and allow_dev_mock_mode=False"
        )

    async def complete_with_fallback(
        self,
        *,
        tenant: dict[str, Any],
        requested_model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.2,
        max_tokens: int = 512,
        extra_params: Optional[dict[str, Any]] = None,
        provider_overrides: Optional[dict[str, dict[str, Any]]] = None,
        workspace_id: Optional[str] = None,
        simulate_primary_failure: bool = False,
    ) -> dict[str, Any]:
        prompt_text = "\n".join(str(m.get("content", "")) for m in messages)
        est_prompt_tokens = estimate_tokens(prompt_text)
        candidates, routing_reason = self.select_candidate_models(
            tenant=tenant,
            requested_model=requested_model,
            prompt_text=prompt_text,
        )

        errors: list[str] = []
        attempts: list[dict[str, Any]] = []
        ws_prefix = f"{workspace_id}:" if workspace_id else ""
        attempt_num = 0
        possible_duplicate = False
        fallback_on_timeout = bool(tenant.get("fallback_on_timeout", False))
        fallback_reason = ""

        for idx, model in enumerate(candidates):
            provider, skip_cls, skip_msg = self._check_candidate_compatibility(
                model=model,
                est_prompt_tokens=est_prompt_tokens,
                max_tokens=max_tokens,
                stream=False,
                tenant=tenant,
                provider_overrides=provider_overrides,
            )
            if skip_cls:
                attempt_num += 1
                attempts.append({
                    "attempt_number": attempt_num,
                    "provider": provider or "unknown",
                    "model": model,
                    "outcome": "skipped",
                    "error_class": skip_cls,
                    "error_message": skip_msg or "",
                    "latency_ms": 0.0,
                })
                errors.append(skip_msg or skip_cls)
                if not fallback_reason:
                    fallback_reason = skip_cls
                continue

            assert provider is not None
            circuit_key = f"{ws_prefix}{provider}:{model}"
            allowed, cb_state = self._cb.allow_request(circuit_key)
            if not allowed:
                attempt_num += 1
                msg = f"{circuit_key} skipped (circuit OPEN)"
                attempts.append({
                    "attempt_number": attempt_num,
                    "provider": provider,
                    "model": model,
                    "outcome": "skipped",
                    "error_class": "circuit_open",
                    "error_message": msg,
                    "latency_ms": 0.0,
                })
                errors.append(msg)
                if not fallback_reason:
                    fallback_reason = "circuit_open"
                continue

            # Retry once on 429 only when Retry-After <= _MAX_RETRY_AFTER_WAIT
            for sub_try in range(2):
                attempt_num += 1
                t0 = time.perf_counter()
                try:
                    if simulate_primary_failure and idx == 0:
                        raise RuntimeError(f"Simulated upstream 503 failure on {circuit_key}")
                    res = await self._call_upstream(
                        provider,
                        model,
                        messages,
                        temperature,
                        max_tokens,
                        extra_params=extra_params,
                        provider_overrides=provider_overrides,
                    )
                    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
                    self._cb.record_success(circuit_key)
                    self.record_model_latency(workspace_id or "global", provider, model, latency_ms)
                    set_circuit_state_metric(provider, model, "CLOSED")

                    p_tok = int(res["prompt_tokens"])
                    c_tok = int(res["completion_tokens"])
                    spec = resolve_model_spec(model, tenant=tenant, provider_overrides=provider_overrides)
                    price_known = bool(spec.price_known) if spec else (not model.startswith("ollama/"))
                    cost_usd = calculate_cost_usd(model, p_tok, c_tok)
                    attempts.append({
                        "attempt_number": attempt_num,
                        "provider": res.get("provider", provider),
                        "model": model,
                        "outcome": "success",
                        "error_class": "",
                        "error_message": "",
                        "latency_ms": latency_ms,
                    })
                    return {
                        "content": res["content"],
                        "model_used": model,
                        "provider": res.get("provider", provider),
                        "is_mock": bool(res.get("is_mock", False)),
                        "usage_estimated": bool(res.get("usage_estimated", False)),
                        "fallback_triggered": len(attempts) > 1 and any(a["outcome"] != "success" for a in attempts),
                        "routing_reason": routing_reason,
                        "fallback_reason": fallback_reason if len(attempts) > 1 else "",
                        "prompt_tokens": p_tok,
                        "completion_tokens": c_tok,
                        "cost_usd": cost_usd,
                        "cost_source": "estimated" if res.get("usage_estimated") else "provider_reported",
                        "pricing_version": PRICING_VERSION,
                        "price_known": price_known,
                        "possible_duplicate": possible_duplicate,
                        "latency_ms": latency_ms,
                        "errors_before_success": errors,
                        "attempts": attempts,
                    }
                except NonRetryableProviderError as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
                    record_provider_error_metric(provider, model, "auth_error")
                    attempts.append({
                        "attempt_number": attempt_num,
                        "provider": provider,
                        "model": model,
                        "outcome": "failed",
                        "error_class": "client_error_4xx",
                        "error_message": str(exc)[:300],
                        "latency_ms": latency_ms,
                    })
                    exc.attempts = attempts  # type: ignore[attr-defined]
                    exc.routing_reason = routing_reason  # type: ignore[attr-defined]
                    raise
                except ProviderRateLimitError as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
                    if sub_try == 0 and exc.retry_after is not None and exc.retry_after <= _MAX_RETRY_AFTER_WAIT:
                        attempts.append({
                            "attempt_number": attempt_num,
                            "provider": provider,
                            "model": model,
                            "outcome": "retry",
                            "error_class": "rate_limited",
                            "error_message": f"{exc} (waiting {exc.retry_after}s)",
                            "latency_ms": latency_ms,
                        })
                        await asyncio.sleep(exc.retry_after)
                        continue
                    self._cb.record_failure(
                        circuit_key,
                        threshold=self._settings.circuit_failure_threshold,
                        recovery_seconds=self._settings.circuit_recovery_seconds,
                    )
                    record_provider_error_metric(provider, model, "rate_limited")
                    set_circuit_state_metric(provider, model, "OPEN" if self._cb.allow_request(circuit_key)[1] == "OPEN" else "CLOSED")
                    attempts.append({
                        "attempt_number": attempt_num,
                        "provider": provider,
                        "model": model,
                        "outcome": "failed",
                        "error_class": "rate_limited",
                        "error_message": str(exc)[:300],
                        "latency_ms": latency_ms,
                    })
                    errors.append(f"{circuit_key}: {exc}")
                    if not fallback_reason:
                        fallback_reason = "rate_limited"
                    break
                except ProviderAuthError as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
                    record_provider_error_metric(provider, model, "auth_error")
                    attempts.append({
                        "attempt_number": attempt_num,
                        "provider": provider,
                        "model": model,
                        "outcome": "failed",
                        "error_class": "auth_error",
                        "error_message": str(exc)[:300],
                        "latency_ms": latency_ms,
                    })
                    errors.append(f"{circuit_key}: {exc}")
                    if not fallback_reason:
                        fallback_reason = "auth_error"
                    break
                except ProviderModelNotFoundError as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
                    record_provider_error_metric(provider, model, "auth_error")
                    attempts.append({
                        "attempt_number": attempt_num,
                        "provider": provider,
                        "model": model,
                        "outcome": "failed",
                        "error_class": "model_not_found",
                        "error_message": str(exc)[:300],
                        "latency_ms": latency_ms,
                    })
                    errors.append(f"{circuit_key}: {exc}")
                    if not fallback_reason:
                        fallback_reason = "model_not_found"
                    break
                except ProviderTimeoutAmbiguousError as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
                    possible_duplicate = True
                    self._cb.record_failure(
                        circuit_key,
                        threshold=self._settings.circuit_failure_threshold,
                        recovery_seconds=self._settings.circuit_recovery_seconds,
                    )
                    record_provider_error_metric(provider, model, "rate_limited")
                    set_circuit_state_metric(provider, model, "OPEN" if self._cb.allow_request(circuit_key)[1] == "OPEN" else "CLOSED")
                    attempts.append({
                        "attempt_number": attempt_num,
                        "provider": provider,
                        "model": model,
                        "outcome": "failed",
                        "error_class": "timeout_ambiguous",
                        "error_message": str(exc)[:300],
                        "latency_ms": latency_ms,
                    })
                    errors.append(f"{circuit_key}: {exc}")
                    if not fallback_reason:
                        fallback_reason = "timeout_ambiguous"
                    if not fallback_on_timeout:
                        err = ProviderUnavailableError(
                            f"Upstream timed out (possible duplicate) and policy disallows timeout fallback: {exc}"
                        )
                        err.attempts = attempts  # type: ignore[attr-defined]
                        err.routing_reason = routing_reason  # type: ignore[attr-defined]
                        err.possible_duplicate = True  # type: ignore[attr-defined]
                        raise err from exc
                    break
                except Exception as exc:
                    latency_ms = round((time.perf_counter() - t0) * 1000, 2)
                    self._cb.record_failure(
                        circuit_key,
                        threshold=self._settings.circuit_failure_threshold,
                        recovery_seconds=self._settings.circuit_recovery_seconds,
                    )
                    record_provider_error_metric(provider, model, "rate_limited")
                    set_circuit_state_metric(provider, model, "OPEN" if self._cb.allow_request(circuit_key)[1] == "OPEN" else "CLOSED")
                    err_cls = "connect_error" if isinstance(exc, (ConnectionError, httpx.ConnectError)) else "upstream_error"
                    record_provider_error_metric(provider, model, err_cls)
                    attempts.append({
                        "attempt_number": attempt_num,
                        "provider": provider,
                        "model": model,
                        "outcome": "failed",
                        "error_class": err_cls,
                        "error_message": str(exc)[:300],
                        "latency_ms": latency_ms,
                    })
                    errors.append(f"{circuit_key}: {exc}")
                    if not fallback_reason:
                        fallback_reason = err_cls
                    break

        err = ProviderUnavailableError(f"All provider candidates failed: {'; '.join(errors)}")
        err.attempts = attempts  # type: ignore[attr-defined]
        err.routing_reason = routing_reason  # type: ignore[attr-defined]
        err.possible_duplicate = possible_duplicate  # type: ignore[attr-defined]
        raise err

    async def stream_with_fallback(
        self,
        *,
        tenant: dict[str, Any],
        requested_model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.2,
        max_tokens: int = 512,
        extra_params: Optional[dict[str, Any]] = None,
        provider_overrides: Optional[dict[str, dict[str, Any]]] = None,
        workspace_id: Optional[str] = None,
    ) -> tuple[str, str, bool, AsyncIterator[str]]:
        """Open a genuine upstream SSE stream for the first healthy candidate, or fall back."""
        prompt_text = "\n".join(str(m.get("content", "")) for m in messages)
        est_prompt_tokens = estimate_tokens(prompt_text)
        candidates, _ = self.select_candidate_models(tenant=tenant, requested_model=requested_model, prompt_text=prompt_text)
        ws_prefix = f"{workspace_id}:" if workspace_id else ""

        if self._transport_fn is not None:
            res = await self.complete_with_fallback(
                tenant=tenant,
                requested_model=requested_model,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                extra_params=extra_params,
                provider_overrides=provider_overrides,
                workspace_id=workspace_id,
            )

            async def _mock_stream() -> AsyncIterator[str]:
                for word in str(res["content"]).split(" "):
                    yield word + " "

            return res["model_used"], res["provider"], bool(res["fallback_triggered"]), _mock_stream()

        errors: list[str] = []
        for idx, model in enumerate(candidates):
            provider, skip_cls, skip_msg = self._check_candidate_compatibility(
                model=model,
                est_prompt_tokens=est_prompt_tokens,
                max_tokens=max_tokens,
                stream=True,
                tenant=tenant,
                provider_overrides=provider_overrides,
            )
            if skip_cls:
                errors.append(skip_msg or skip_cls)
                continue
            assert provider is not None
            circuit_key = f"{ws_prefix}{provider}:{model}"
            allowed, _ = self._cb.allow_request(circuit_key)
            if not allowed:
                errors.append(f"{circuit_key} skipped (circuit OPEN)")
                continue

            key, base_url = self._resolve_credentials(provider, provider_overrides)
            try:
                client = build_safe_async_client(
                    base_url, allow_private=self._settings.private_provider_urls_allowed(), timeout=30.0
                )
                if provider in ("groq", "openai"):
                    req_body: dict[str, Any] = {
                        "model": model,
                        "messages": messages,
                        "temperature": temperature,
                        "max_tokens": max_tokens,
                        "stream": True,
                    }
                    for k in ("top_p", "stop", "presence_penalty", "frequency_penalty"):
                        if extra_params and extra_params.get(k) is not None:
                            req_body[k] = extra_params[k]
                    cm = client.stream(
                        "POST",
                        f"{base_url}/chat/completions",
                        headers={"Authorization": f"Bearer {key}"},
                        json=req_body,
                    )
                    resp = await cm.__aenter__()
                    if resp.status_code >= 300:
                        await cm.__aexit__(None, None, None)
                        await client.aclose()
                        self._raise_for_http_status(provider, resp)

                    async def _openai_iter(_client=client, _cm=cm, _resp=resp, _ck=circuit_key) -> AsyncIterator[str]:
                        try:
                            finished = False
                            async for line in _resp.aiter_lines():
                                if not line.startswith("data:"):
                                    continue
                                payload = line[5:].strip()
                                if payload == "[DONE]":
                                    finished = True
                                    break
                                chunk = _json.loads(payload)
                                if chunk.get("error"):
                                    raise RuntimeError("Upstream reported an error mid-stream")
                                choice = (chunk.get("choices") or [{}])[0]
                                delta = (choice.get("delta") or {}).get("content")
                                if delta:
                                    yield delta
                                if choice.get("finish_reason"):
                                    finished = True
                            if not finished:
                                raise RuntimeError("Upstream stream ended before completion")
                            self._cb.record_success(_ck)
                        except Exception:
                            self._cb.record_failure(
                                _ck,
                                threshold=self._settings.circuit_failure_threshold,
                                recovery_seconds=self._settings.circuit_recovery_seconds,
                            )
                            raise
                        finally:
                            await _cm.__aexit__(None, None, None)
                            await _client.aclose()

                    return model, provider, idx > 0, _openai_iter()

                if provider == "ollama":
                    cm = client.stream(
                        "POST",
                        f"{base_url}/api/chat",
                        json={"model": model.removeprefix("ollama/"), "messages": messages, "stream": True},
                    )
                    resp = await cm.__aenter__()
                    if resp.status_code >= 300:
                        await cm.__aexit__(None, None, None)
                        await client.aclose()
                        self._raise_for_http_status("ollama", resp)

                    async def _ollama_iter(_client=client, _cm=cm, _resp=resp, _ck=circuit_key) -> AsyncIterator[str]:
                        try:
                            finished = False
                            async for line in _resp.aiter_lines():
                                if not line.strip():
                                    continue
                                chunk = _json.loads(line)
                                if chunk.get("error"):
                                    raise RuntimeError("Upstream reported an error mid-stream")
                                delta = (chunk.get("message") or {}).get("content")
                                if delta:
                                    yield delta
                                if chunk.get("done"):
                                    finished = True
                            if not finished:
                                raise RuntimeError("Upstream stream ended before completion")
                            self._cb.record_success(_ck)
                        except Exception:
                            self._cb.record_failure(
                                _ck,
                                threshold=self._settings.circuit_failure_threshold,
                                recovery_seconds=self._settings.circuit_recovery_seconds,
                            )
                            raise
                        finally:
                            await _cm.__aexit__(None, None, None)
                            await _client.aclose()

                    return model, provider, idx > 0, _ollama_iter()
            except NonRetryableProviderError:
                raise
            except (ProviderAuthError, ProviderModelNotFoundError) as exc:
                errors.append(f"{circuit_key}: {exc}")
            except Exception as exc:
                self._cb.record_failure(
                    circuit_key,
                    threshold=self._settings.circuit_failure_threshold,
                    recovery_seconds=self._settings.circuit_recovery_seconds,
                )
                errors.append(f"{circuit_key}: {exc}")

        raise ProviderUnavailableError(f"All streaming provider candidates failed: {'; '.join(errors)}")

    async def test_provider_connection(
        self,
        provider: str,
        *,
        provider_overrides: Optional[dict[str, dict[str, Any]]] = None,
        workspace_id: Optional[str] = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        prov = provider.lower().strip()
        checked_at = datetime.now(timezone.utc).isoformat()
        result: dict[str, Any] = {
            "provider": prov,
            "configured": False,
            "reachable": False,
            "auth_valid": False,
            "available_models": [],
            "latency_ms": 0.0,
            "error": None,
            "checked_at": checked_at,
        }

        try:
            key, base_url = self._resolve_credentials(prov, provider_overrides)
            if prov in ("groq", "openai"):
                if not key:
                    result["error"] = f"{prov.upper()}_API_KEY is not configured"
                else:
                    result["configured"] = True
                    async with build_safe_async_client(
                        base_url, allow_private=self._settings.private_provider_urls_allowed(), timeout=10.0
                    ) as client:
                        resp = await client.get(
                            f"{base_url}/models",
                            headers={"Authorization": f"Bearer {key}"},
                        )
                    result["latency_ms"] = round((time.perf_counter() - t0) * 1000, 2)
                    if resp.status_code == 200:
                        models = [m.get("id") for m in resp.json().get("data", []) if m.get("id")]
                        result.update({"reachable": True, "auth_valid": True, "available_models": models[:25]})
                    elif resp.status_code in (401, 403):
                        result.update({"reachable": True, "auth_valid": False, "error": f"Authentication failed (HTTP {resp.status_code})"})
                    else:
                        result.update({"reachable": True, "error": f"HTTP {resp.status_code}"})
            elif prov == "ollama":
                result["configured"] = True
                async with build_safe_async_client(
                    base_url, allow_private=self._settings.private_provider_urls_allowed(), timeout=5.0
                ) as client:
                    resp = await client.get(f"{base_url}/api/tags")
                result["latency_ms"] = round((time.perf_counter() - t0) * 1000, 2)
                if resp.status_code == 200:
                    models = [m.get("name") for m in resp.json().get("models", []) if m.get("name")]
                    result.update({"reachable": True, "auth_valid": True, "available_models": models[:25]})
                else:
                    result.update({"reachable": True, "error": f"HTTP {resp.status_code}"})
            else:
                result["error"] = f"Unknown provider '{prov}'"
        except Exception as exc:
            result["latency_ms"] = round((time.perf_counter() - t0) * 1000, 2)
            result["error"] = str(exc)

        self._last_tests.setdefault(workspace_id or "", {})[prov] = result
        return result

    def get_last_tests(self, workspace_id: Optional[str] = None) -> dict[str, Any]:
        return dict(self._last_tests.get(workspace_id or "", {}))

    def get_health_snapshot(self, workspace_id: Optional[str] = None) -> list[dict[str, Any]]:
        raw = self._cb.get_snapshot(workspace_id=workspace_id)
        ws_prefix = f"{workspace_id}:" if workspace_id else ""
        items: list[dict[str, Any]] = []
        for k, v in raw.items():
            target = k[len(ws_prefix):] if ws_prefix and k.startswith(ws_prefix) else k
            items.append({
                "target": target,
                "circuit_state": v.get("state", "CLOSED"),
                "failures": int(v.get("failures", 0)),
                "total_failures": int(v.get("total_failures", 0)),
                "total_successes": int(v.get("total_successes", 0)),
            })
        return items
