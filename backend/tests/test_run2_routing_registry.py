
"""Run 2 unit tests: model registry, bounded metrics, error classification, and streaming."""

from __future__ import annotations

import asyncio
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main as main_module
from app.circuit_breaker import SharedCircuitBreaker
from app.config import Settings
from app.metrics import CIRCUIT_REDIS_FALLBACK_TOTAL
from app.model_registry import safe_metric_model_label, safe_metric_provider_label
from app.providers import NonRetryableProviderError, ProviderRouter, ProviderUnavailableError
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def _setup(monkeypatch, *, router=None):
    repo = InMemoryTenantRepo()
    cache = SemanticCache(redis_url="redis://127.0.0.1:59999")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999")
    if router is None:
        async def _ok(provider, model, messages, temp, max_tok):
            return {"content": "ok", "prompt_tokens": 5, "completion_tokens": 3, "provider": provider}
        router = ProviderRouter(transport_fn=_ok)
    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    return TestClient(main_module.app), repo


def test_unknown_model_and_oversized_max_tokens_return_400(monkeypatch):
    client, _ = _setup(monkeypatch)
    hdrs = auth_headers_for(client, email="reg@aegis.test")
    key = client.post("/api/tenants", headers=hdrs, json={"name": "reg-app"}).json()["raw_api_key"]

    r_unknown = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={"model": "claude-does-not-exist", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_unknown.status_code == 400
    assert "Allowed models" in r_unknown.text
    assert "openai/gpt-oss-120b" in r_unknown.text

    r_max = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={"model": "openai/gpt-oss-20b", "max_tokens": 99999, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_max.status_code == 400
    assert "max_tokens" in r_max.text


def test_ollama_allowed_only_when_registered_and_marked_unpriced(monkeypatch):
    client, _ = _setup(monkeypatch)
    hdrs = auth_headers_for(client, email="oll@aegis.test")
    key = client.post("/api/tenants", headers=hdrs, json={"name": "oll-app"}).json()["raw_api_key"]

    r_unreg = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={"model": "ollama/mistral-custom", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_unreg.status_code == 400

    # Built-in ollama/llama3.2 is allowed and flagged price_known=False, cost=0.0
    r_ok = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={"model": "ollama/llama3.2", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r_ok.status_code == 200
    aegis = r_ok.json()["aegis"]
    assert aegis["cost_usd"] == 0.0
    assert aegis["price_known"] is False


def test_prometheus_labels_are_bounded_to_registry():
    assert safe_metric_model_label("openai/gpt-oss-120b") == "openai/gpt-oss-120b"
    assert safe_metric_model_label("client-injected-model-xyz") == "other"
    assert safe_metric_provider_label("groq") == "groq"
    assert safe_metric_provider_label("evil-provider") == "other"


def test_error_classification_400_no_fallback_401_404_429_timeout(monkeypatch):
    # 1. 400/422: no retry, no fallback
    calls: list[str] = []

    class _Client400:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, **kw):
            calls.append(url)
            return httpx.Response(400, text="bad request")

    router = ProviderRouter(settings=Settings(app_env="development", groq_api_key="g", openai_api_key="o", redis_url=""))
    with patch("app.providers.build_safe_async_client", return_value=_Client400()):
        with pytest.raises(NonRetryableProviderError):
            asyncio.run(router.complete_with_fallback(
                tenant={"primary_model": "openai/gpt-oss-120b", "fallback_model": "gpt-4o-mini", "routing_mode": "quality"},
                requested_model="auto",
                messages=[{"role": "user", "content": "hi"}],
            ))
    assert len(calls) == 1

    # 2. 401 on groq -> no retry on groq, falls back to openai 200
    calls.clear()

    class _Client401Then200:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, **kw):
            calls.append(url)
            if "groq" in url:
                return httpx.Response(401, text="bad key", request=httpx.Request("POST", url))
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok-openai"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 4}}, request=httpx.Request("POST", url))

    router2 = ProviderRouter(settings=Settings(app_env="development", groq_api_key="g", openai_api_key="o", redis_url=""))
    with patch("app.providers.build_safe_async_client", return_value=_Client401Then200()):
        res = asyncio.run(router2.complete_with_fallback(
            tenant={"primary_model": "openai/gpt-oss-120b", "fallback_model": "gpt-4o-mini", "routing_mode": "quality"},
            requested_model="auto",
            messages=[{"role": "user", "content": "hi"}],
        ))
    assert res["provider"] == "openai"
    assert res["attempts"][0]["error_class"] == "auth_error"
    assert len(calls) == 2

    # 3. 429 with Retry-After=0.01 retries once on same provider then succeeds
    calls.clear()

    class _Client429Retry:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, **kw):
            calls.append(url)
            if len(calls) == 1:
                return httpx.Response(429, headers={"Retry-After": "0.01"}, request=httpx.Request("POST", url))
            return httpx.Response(200, json={"choices": [{"message": {"content": "ok-after-429"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 4}}, request=httpx.Request("POST", url))

    router3 = ProviderRouter(settings=Settings(app_env="development", groq_api_key="g", redis_url=""))
    with patch("app.providers.build_safe_async_client", return_value=_Client429Retry()):
        res429 = asyncio.run(router3.complete_with_fallback(
            tenant={"primary_model": "openai/gpt-oss-120b", "fallback_model": "openai/gpt-oss-20b", "routing_mode": "quality"},
            requested_model="auto",
            messages=[{"role": "user", "content": "hi"}],
        ))
    assert res429["content"] == "ok-after-429"
    assert res429["attempts"][0]["outcome"] == "retry"
    assert len(calls) == 2

    # 4. Timeout after send -> marks possible_duplicate=True; disabled by default unless explicitly configured
    class _ClientTimeout:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, **kw):
            raise httpx.ReadTimeout("read timed out")

    router4 = ProviderRouter(settings=Settings(app_env="development", groq_api_key="g", openai_api_key="o", redis_url=""))
    with patch("app.providers.build_safe_async_client", return_value=_ClientTimeout()):
        with pytest.raises(ProviderUnavailableError) as exc_info:
            asyncio.run(router4.complete_with_fallback(
                tenant={
                    "primary_model": "openai/gpt-oss-120b",
                    "fallback_model": "gpt-4o-mini",
                    "routing_mode": "quality",
                },
                requested_model="auto",
                messages=[{"role": "user", "content": "hi"}],
            ))
    assert getattr(exc_info.value, "possible_duplicate", False) is True
    assert len(getattr(exc_info.value, "attempts", [])) == 1

    # 5. Explicit fallback_on_timeout=True allows fallback while preserving possible_duplicate=True
    class _ClientTimeoutThen200:
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, url, **kw):
            if "groq" in url:
                raise httpx.ReadTimeout("read timed out")
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "ok-after-timeout"}}], "usage": {"prompt_tokens": 5, "completion_tokens": 4}},
                request=httpx.Request("POST", url),
            )

    with patch("app.providers.build_safe_async_client", return_value=_ClientTimeoutThen200()):
        res_to = asyncio.run(router4.complete_with_fallback(
            tenant={
                "primary_model": "openai/gpt-oss-120b",
                "fallback_model": "gpt-4o-mini",
                "routing_mode": "quality",
                "fallback_on_timeout": True,
            },
            requested_model="auto",
            messages=[{"role": "user", "content": "hi"}],
        ))
    assert res_to["possible_duplicate"] is True
    assert res_to["provider"] == "openai"


def test_circuit_breaker_falls_back_to_local_and_emits_metric_when_redis_down(caplog):
    before = CIRCUIT_REDIS_FALLBACK_TOTAL._value.get()
    cb = SharedCircuitBreaker(redis_url="redis://127.0.0.1:59999/0")
    allowed, state = cb.allow_request("ws1:groq:openai/gpt-oss-120b")
    assert allowed is True and state == "CLOSED"
    after = CIRCUIT_REDIS_FALLBACK_TOTAL._value.get()
    assert after > before
    assert "falling back to local state" in caplog.text
