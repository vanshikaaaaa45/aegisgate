"""Regression tests for the final audit. All run in-process with no external services."""

from __future__ import annotations

import asyncio

import pytest

from app.config import Settings
from app.finops_agent import _heuristic_finops_proposal, _redact_telemetry
from app.providers import ProviderRouter
from app.semantic_cache import SemanticCache
from app.url_guard import validate_provider_base_url


def _cache(similarity: bool) -> SemanticCache:
    return SemanticCache(redis_url="redis://127.0.0.1:1", similarity_enabled=similarity)


def _store(cache: SemanticCache, prompt: str, **kw):
    cache.store(
        tenant_id="t1", prompt=prompt, response_text="cached", model_used="m", provider="p",
        prompt_tokens=1, completion_tokens=1, cost_saved_usd=0.0, model_requested="auto", **kw,
    )


def test_default_cache_never_matches_near_duplicates():
    c = _cache(False)
    safe = "Is it safe to give ibuprofen to a patient with kidney disease? Explain in detail."
    _store(c, safe)
    assert c.lookup("t1", safe, model="auto")["match_type"] == "exact"
    assert c.lookup("t1", safe.replace("safe", "unsafe"), threshold=0.5, model="auto") is None


def test_cache_is_tenant_scoped_and_position_aware():
    c = _cache(False)
    _store(c, "hello", messages=[{"role": "user", "content": "hello"}])
    assert c.lookup("other-tenant", "hello", messages=[{"role": "user", "content": "hello"}], model="auto") is None
    a = [{"role": "user", "content": "X"}, {"role": "assistant", "content": "Y"}]
    b = [{"role": "assistant", "content": "Y"}, {"role": "user", "content": "X"}]
    assert c.build_context_hashes(tenant_id="t", prompt="X", messages=a)[0] != c.build_context_hashes(tenant_id="t", prompt="X", messages=b)[0]


def test_global_provider_key_is_not_sent_to_workspace_url():
    router = ProviderRouter(settings=Settings(groq_api_key="OPERATOR-SECRET"))
    key, url = router._resolve_credentials("groq", {"groq": {"api_key": "", "base_url": "https://evil.example/v1"}})
    assert key == "" and url == "https://evil.example/v1"
    key, _ = router._resolve_credentials("groq", None)
    assert key == "OPERATOR-SECRET"


@pytest.mark.parametrize("url", ["ftp://x.com", "file:///etc/passwd", "http://user:pw@example.com", "notaurl"])
def test_invalid_urls_rejected_even_when_private_allowed(url):
    with pytest.raises(ValueError):
        validate_provider_base_url(url, allow_private=True)


def test_private_urls_rejected_in_strict_mode():
    for url in ("http://example.com", "https://127.0.0.1", "https://10.0.0.5", "https://[::1]"):
        with pytest.raises(ValueError):
            validate_provider_base_url(url, allow_private=False)


def test_production_config_blocks_private_urls_by_default():
    assert Settings(app_env="production").private_provider_urls_allowed() is False
    assert Settings(app_env="development").private_provider_urls_allowed() is True


def test_finops_does_not_tune_threshold_or_invent_savings_without_traffic():
    tel = {"spend": {"total_requests": 0}, "cache": {}, "guardrails": {}, "health": {}, "tenants": {"tenants": []}}
    prop, ev = _heuristic_finops_proposal(tel, 0.0)
    assert prop.projected_savings_pct == 0.0 and ev["observed_success_rate"] is None


def test_finops_leaves_threshold_alone_when_exact_match_cache():
    tel = {
        "spend": {"total_requests": 10, "total_cost_usd": 1.0},
        "cache": {"cache_hit_rate_pct": 0.0}, "guardrails": {}, "health": {},
        "tenants": {"tenants": [{"routing_mode": "quality", "cache_threshold": 0.9}]},
    }
    prop, _ = _heuristic_finops_proposal(tel, 1.0, similarity_enabled=False)
    assert prop.cache_threshold == 0.9
    lowered, _ = _heuristic_finops_proposal(tel, 1.0, similarity_enabled=True)
    assert lowered.cache_threshold < 0.9


def test_prompt_text_is_stripped_before_telemetry_leaves_the_process():
    out = _redact_telemetry({"cache": {"recent_requests": [{"prompt_preview": "secret", "status": "ok", "error_message": "x"}]}})
    assert out == {"cache": {"recent_requests": [{"status": "ok"}]}}
