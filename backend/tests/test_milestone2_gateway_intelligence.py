"""Milestone 2 unit tests: intelligent cost, latency, weighted, task, and health-aware routing."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import main as main_module
from app.providers import ProviderRouter, classify_task
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def _setup(monkeypatch, *, transport_fn=None):
    repo = InMemoryTenantRepo()
    cache = SemanticCache(redis_url="redis://127.0.0.1:59999")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999")

    async def _ok(provider, model, messages, temp, max_tok):
        return {"content": "ok", "prompt_tokens": 20, "completion_tokens": 10, "provider": provider}

    router = ProviderRouter(transport_fn=transport_fn or _ok)
    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    return TestClient(main_module.app), repo, router


def test_cost_aware_and_health_aware_routing():
    router = ProviderRouter()
    tenant = {
        "workspace_id": "ws-1",
        "primary_model": "gpt-4o",
        "fallback_model": "gpt-4o-mini",
        "fallback_chain": ["gpt-4o", "gpt-4o-mini", "openai/gpt-oss-20b"],
        "routing_mode": "cost",
    }
    cands, reason = router.select_candidate_models(tenant=tenant, requested_model="auto", prompt_text="hello")
    assert reason == "policy:cost"
    # openai/gpt-oss-20b is cheaper than gpt-4o-mini and openai/gpt-oss-120b
    assert cands[0] == "openai/gpt-oss-20b"

    # Trip circuit for groq:openai/gpt-oss-20b -> health-aware routing deprioritizes it
    for _ in range(3):
        router._cb.record_failure("ws-1:groq:openai/gpt-oss-20b", threshold=3, recovery_seconds=30)
    cands2, _ = router.select_candidate_models(tenant=tenant, requested_model="auto", prompt_text="hello")
    assert cands2[0] == "gpt-4o-mini"
    assert cands2[-1] == "openai/gpt-oss-20b"


def test_latency_aware_routing_uses_observed_ema_latency():
    router = ProviderRouter()
    tenant = {
        "workspace_id": "ws-lat",
        "primary_model": "openai/gpt-oss-120b",
        "fallback_model": "gpt-4o-mini",
        "fallback_chain": ["openai/gpt-oss-120b", "gpt-4o-mini", "openai/gpt-oss-20b"],
        "routing_mode": "latency",
    }
    router.record_model_latency("ws-lat", "groq", "openai/gpt-oss-120b", 420.0)
    router.record_model_latency("ws-lat", "groq", "openai/gpt-oss-20b", 180.0)
    router.record_model_latency("ws-lat", "openai", "gpt-4o-mini", 65.0)

    cands, reason = router.select_candidate_models(tenant=tenant, requested_model="auto", prompt_text="hi")
    assert reason == "policy:latency"
    assert cands == ["gpt-4o-mini", "openai/gpt-oss-20b", "openai/gpt-oss-120b"]


def test_weighted_routing_distribution():
    router = ProviderRouter()
    tenant = {
        "workspace_id": "ws-w",
        "primary_model": "openai/gpt-oss-120b",
        "fallback_model": "gpt-4o-mini",
        "routing_mode": "weighted",
        "routing_weights": {"openai/gpt-oss-120b": 80, "gpt-4o-mini": 20},
    }
    c1, r1 = router.select_candidate_models(tenant=tenant, requested_model="auto", prompt_text="hi", weight_roll=0.1)
    c2, r2 = router.select_candidate_models(tenant=tenant, requested_model="auto", prompt_text="hi", weight_roll=0.95)
    assert c1[0] == "openai/gpt-oss-120b"
    assert r1 == "policy:weighted:openai/gpt-oss-120b"
    assert c2[0] == "gpt-4o-mini"
    assert r2 == "policy:weighted:gpt-4o-mini"


def test_task_based_routing_and_custom_rules():
    assert classify_task("Please summarize this article in bullet points") == "summarization"
    assert classify_task("Debug this Python SQL query") == "coding"
    assert classify_task("Architect and analyze tradeoffs in depth") == "reasoning"
    assert classify_task("Hello there") == "general"

    router = ProviderRouter()
    tenant = {
        "workspace_id": "ws-t",
        "primary_model": "openai/gpt-oss-120b",
        "fallback_model": "openai/gpt-oss-20b",
        "routing_mode": "task",
        "routing_rules": {"summarization": "gpt-4o-mini"},
    }
    c_sum, r_sum = router.select_candidate_models(tenant=tenant, requested_model="auto", prompt_text="Summarize this note")
    assert c_sum[0] == "gpt-4o-mini"
    assert r_sum == "policy:task:summarization:rule"

    c_code, r_code = router.select_candidate_models(tenant=tenant, requested_model="auto", prompt_text="Refactor this Python function")
    assert c_code[0] == "openai/gpt-oss-120b"
    assert r_code == "policy:task:coding:capable"


def test_routing_simulate_endpoint_explainable_and_workspace_isolated(monkeypatch):
    client, _, _ = _setup(monkeypatch)
    h_a = auth_headers_for(client, email="rt_a@aegis.test")
    h_b = auth_headers_for(client, email="rt_b@aegis.test")
    tid = client.post(
        "/api/tenants",
        headers=h_a,
        json={"name": "rt-app", "routing_mode": "task", "routing_rules": {"summarization": "gpt-4o-mini"}},
    ).json()["tenant"]["id"]

    sim = client.post("/api/routing/simulate", headers=h_a, json={"tenant_id": tid, "prompt": "Summarize this log"})
    assert sim.status_code == 200
    body = sim.json()
    assert body["selected_model"] == "gpt-4o-mini"
    assert body["task_classification"] == "summarization"
    assert body["routing_reason"] == "policy:task:summarization:rule"
    assert len(body["candidates"]) >= 1
    assert "blended_cost_per_1m_usd" in body["candidates"][0]

    # Cross-workspace isolation
    assert client.post("/api/routing/simulate", headers=h_b, json={"tenant_id": tid, "prompt": "Summarize this log"}).status_code == 403


def test_intelligent_routing_with_fallback_and_budget_policy(monkeypatch):
    calls: list[tuple[str, str]] = []

    async def _flaky(provider, model, messages, temp, max_tok):
        calls.append((provider, model))
        if model == "gpt-4o-mini":
            raise RuntimeError("503 upstream overloaded")
        return {"content": "ok", "prompt_tokens": 20, "completion_tokens": 10, "provider": provider}

    client, repo, _ = _setup(monkeypatch, transport_fn=_flaky)
    hdrs = auth_headers_for(client, email="rt_fb@aegis.test")
    created = client.post(
        "/api/tenants",
        headers=hdrs,
        json={
            "name": "rt-fb-app",
            "daily_budget_usd": 5.0,
            "routing_mode": "task",
            "routing_rules": {"summarization": "gpt-4o-mini"},
            "fallback_model": "openai/gpt-oss-20b",
        },
    ).json()
    r = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": created["raw_api_key"]},
        json={"messages": [{"role": "user", "content": "Summarize this release note"}]},
    )
    assert r.status_code == 200
    assert calls[0] == ("openai", "gpt-4o-mini")
    assert calls[1][1] in ("openai/gpt-oss-120b", "openai/gpt-oss-20b")
    assert all(res["status"] == "reconciled" for res in repo.reservations.values())
