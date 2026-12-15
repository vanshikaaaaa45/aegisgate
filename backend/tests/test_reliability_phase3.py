from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.rate_limiter import RateLimiterUnavailableError, SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def test_cache_context_isolation_different_system_prompt_and_model(monkeypatch):
    repo = InMemoryTenantRepo()
    cache = SemanticCache(redis_url="redis://127.0.0.1:59999")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999")
    calls = {"n": 0}

    class FakeRouter:
        async def complete_with_fallback(self, **kwargs):
            calls["n"] += 1
            return {
                "content": f"response-{calls['n']}",
                "model_used": "openai/gpt-oss-120b",
                "provider": "groq",
                "is_mock": False,
                "usage_estimated": False,
                "fallback_triggered": False,
                "prompt_tokens": 10,
                "completion_tokens": 8,
                "cost_usd": 0.0001,
                "latency_ms": 15.0,
            }

        def get_health_snapshot(self):
            return []

        _last_tests = {}

    monkeypatch.setattr(main_mod, "get_repo", lambda: repo)
    monkeypatch.setattr(main_mod, "get_router", lambda: FakeRouter())
    monkeypatch.setattr(main_mod, "get_rate_limiter", lambda: limiter)
    monkeypatch.setattr(main_mod, "get_semantic_cache", lambda: cache)

    client = TestClient(main_mod.app)
    hdrs = auth_headers_for(client)
    t = client.post("/api/tenants", headers=hdrs, json={"name": "cache-iso-app", "daily_budget_usd": 5.0}).json()
    key = t["raw_api_key"]

    # 1. System prompt A -> miss
    r1 = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={
            "model": "auto",
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": "You are a pirate."},
                {"role": "user", "content": "Explain rate limits"},
            ],
        },
    )
    assert r1.status_code == 200
    assert r1.json()["aegis"]["cache_hit"] is False

    # 2. Different system prompt B -> MUST MISS (no cross-instruction leakage)
    r2 = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={
            "model": "auto",
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": "You are a strict compliance auditor."},
                {"role": "user", "content": "Explain rate limits"},
            ],
        },
    )
    assert r2.status_code == 200
    assert r2.json()["aegis"]["cache_hit"] is False

    # 3. Different model -> MUST MISS
    r3 = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={
            "model": "openai/gpt-oss-20b",
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": "You are a pirate."},
                {"role": "user", "content": "Explain rate limits"},
            ],
        },
    )
    assert r3.status_code == 200
    assert r3.json()["aegis"]["cache_hit"] is False

    # 4. Exact same context -> MUST HIT
    r4 = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={
            "model": "auto",
            "temperature": 0.0,
            "messages": [
                {"role": "system", "content": "You are a pirate."},
                {"role": "user", "content": "Explain rate limits"},
            ],
        },
    )
    assert r4.status_code == 200
    assert r4.json()["aegis"]["cache_hit"] is True
    assert r4.json()["choices"][0]["message"]["content"] == "response-1"

    # 5. bypass_cache=True -> MUST MISS
    r5 = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={
            "model": "auto",
            "temperature": 0.0,
            "bypass_cache": True,
            "messages": [
                {"role": "system", "content": "You are a pirate."},
                {"role": "user", "content": "Explain rate limits"},
            ],
        },
    )
    assert r5.status_code == 200
    assert r5.json()["aegis"]["cache_hit"] is False
    assert calls["n"] == 4


def test_rate_limiter_fail_closed_and_retry_after():
    strict_limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999", fail_open=False)
    with pytest.raises(RateLimiterUnavailableError):
        strict_limiter.check_and_consume_with_retry("tenant-1", 5)

    dev_limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999", fail_open=True)
    ok1, c1, ra1 = dev_limiter.check_and_consume_with_retry("tenant-1", 1)
    assert ok1 is True and c1 == 1 and ra1 == 0
    ok2, c2, ra2 = dev_limiter.check_and_consume_with_retry("tenant-1", 1)
    assert ok2 is False and c2 == 1 and ra2 >= 1


def test_atomic_budget_reservation_prevents_concurrent_overspend():
    repo = InMemoryTenantRepo()
    ws = repo.create_user_and_workspace(
        email="budget@example.com", full_name="B", password_hash="h", workspace_name="WS"
    )["workspace"]
    t = repo.create_tenant(workspace_id=ws["id"], name="budget-app", daily_budget_usd=0.0005)["tenant"]
    tid = t["id"]

    res1 = repo.reserve_daily_budget(tid, 0.0003)
    assert res1 is not None

    # Second concurrent reservation would exceed $0.0005 -> must be rejected
    res2 = repo.reserve_daily_budget(tid, 0.0003)
    assert res2 is None

    # Releasing res1 frees capacity
    repo.release_budget_reservation(res1)
    res3 = repo.reserve_daily_budget(tid, 0.0003)
    assert res3 is not None

