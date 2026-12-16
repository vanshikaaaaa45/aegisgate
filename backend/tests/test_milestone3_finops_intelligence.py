"""Milestone 3 unit tests: FinOps intelligence, anomaly detection, forecasting, reconciliation, and embedding cache."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import main as main_module
from app.finops_agent import FinOpsRunner, reconcile_provider_costs
from app.providers import ProviderRouter
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def _setup(monkeypatch):
    repo = InMemoryTenantRepo()
    cache = SemanticCache(redis_url="redis://127.0.0.1:59999")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999")

    async def _ok(provider, model, messages, temp, max_tok):
        return {"content": "ok", "prompt_tokens": 50, "completion_tokens": 25, "provider": provider}

    router = ProviderRouter(transport_fn=_ok)
    finops = FinOpsRunner(repo=repo, router=router)
    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    monkeypatch.setattr(main_module, "get_finops_runner", lambda: finops)
    return TestClient(main_module.app), repo


def test_finops_intelligence_anomaly_forecast_model_comparison_and_cache_savings(monkeypatch):
    client, repo = _setup(monkeypatch)
    hdrs = auth_headers_for(client, email="m3_intel@aegis.test")
    tid = client.post("/api/tenants", headers=hdrs, json={"name": "m3-app"}).json()["tenant"]["id"]

    # Seed 4 baseline days at ~$0.01/day + 1 spike day at $0.10 + 1 cache hit
    for day, cost, hit in [
        ("2026-12-12T10:00:00Z", 0.01, False),
        ("2026-12-13T10:00:00Z", 0.011, False),
        ("2026-12-14T10:00:00Z", 0.009, False),
        ("2026-12-15T10:00:00Z", 0.01, True),
        ("2026-12-16T10:00:00Z", 0.10, False),
    ]:
        repo.requests.append(
            {
                "id": f"req-{day}",
                "tenant_id": tid,
                "model_used": "gpt-4o",
                "provider": "openai",
                "prompt_tokens": 1000,
                "completion_tokens": 500,
                "cost_usd": cost,
                "cache_hit": hit,
                "status": "success",
                "guardrail_status": "passed",
                "latency_ms": 120.0,
                "created_at": day,
            }
        )

    r = client.get("/api/finops/intelligence?window_days=30", headers=hdrs)
    assert r.status_code == 200
    data = r.json()
    assert data["anomaly"]["anomaly_detected"] is True
    assert data["anomaly"]["severity"] == "high"
    assert data["forecast"]["is_forecast"] is True
    assert data["forecast"]["forecast_7d_usd"] > 0
    assert data["forecast"]["forecast_30d_usd"] > data["forecast"]["forecast_7d_usd"]
    assert data["cache_analytics"]["cache_hits"] == 1
    assert data["cache_analytics"]["estimated_cache_savings_usd"] > 0
    assert len(data["model_comparison"]) == 1
    assert data["model_comparison"][0]["potential_savings_vs_fast_usd"] > 0


def test_live_provider_cost_reconciliation_and_schedule_run(monkeypatch):
    import asyncio

    client, repo = _setup(monkeypatch)
    hdrs = auth_headers_for(client, email="m3_rec@aegis.test")
    ws_id = client.get("/api/auth/me", headers=hdrs).json()["workspace"]["id"]
    tid = client.post("/api/tenants", headers=hdrs, json={"name": "m3-rec-app"}).json()["tenant"]["id"]
    repo.requests.append(
        {
            "id": "r-openai-1",
            "tenant_id": tid,
            "model_used": "gpt-4o",
            "provider": "openai",
            "prompt_tokens": 100,
            "completion_tokens": 50,
            "cost_usd": 1.25,
            "cache_hit": False,
            "status": "success",
            "guardrail_status": "passed",
            "latency_ms": 90.0,
            "created_at": "2026-12-16T10:00:00Z",
        }
    )

    # 1. Mocked OpenAI billing API transport
    async def _mock_openai_costs(url, params, headers):
        return {"data": [{"results": [{"amount": {"value": 1.30}}]}]}

    rec_ok = asyncio.run(
        reconcile_provider_costs(
            repo=repo,
            workspace_id=ws_id,
            provider="openai",
            window_days=30,
            api_key="sk-admin-test",
            transport_fn=_mock_openai_costs,
        )
    )
    assert rec_ok["status"] == "reconciled"
    assert rec_ok["provider_cost_usd"] == 1.30
    assert rec_ok["variance_usd"] == 0.05

    # 2. Unsupported provider via endpoint
    r_groq = client.post("/api/finops/reconcile", headers=hdrs, json={"provider": "groq", "window_days": 30})
    assert r_groq.status_code == 200
    assert r_groq.json()["status"] == "unsupported"

    # 3. Unconfigured OpenAI key via endpoint
    r_unconf = client.post("/api/finops/reconcile", headers=hdrs, json={"provider": "openai", "window_days": 30})
    assert r_unconf.status_code == 200
    assert r_unconf.json()["status"] == "unconfigured"

    # 4. Scheduled FinOps run endpoint
    sched = client.post("/api/finops/schedule/run", headers=hdrs)
    assert sched.status_code == 200
    assert sched.json()["workspaces_scanned"] == 1
    assert sched.json()["recommendations_created"] == 1


def test_embedding_semantic_cache_with_safe_threshold():
    # Custom embedding_fn: cosine similarity between v1 and v2 is ~0.80 (< 0.85 floor),
    # while v1 and v3 is ~0.98 (>= 0.85 floor).
    vectors = {
        "reset password": [1.0, 0.0],
        "change login": [0.80, 0.60],
        "how to reset password": [0.98, 0.199],
    }
    cache = SemanticCache(
        redis_url="redis://127.0.0.1:59999",
        similarity_enabled=True,
        embedding_fn=lambda txt: vectors[txt],
        min_safe_similarity=0.85,
    )
    cache.store(
        tenant_id="t1",
        prompt="reset password",
        response_text="Go to Security Settings.",
        model_used="gpt-4o-mini",
        provider="openai",
        prompt_tokens=10,
        completion_tokens=10,
        cost_saved_usd=0.001,
    )
    # Even if caller passes threshold=0.70, safe floor 0.85 blocks 0.80 match
    assert cache.lookup(tenant_id="t1", prompt="change login", threshold=0.70) is None
    hit = cache.lookup(tenant_id="t1", prompt="how to reset password", threshold=0.70)
    assert hit is not None
    assert hit["match_type"] == "embedding"
    assert hit["similarity"] >= 0.85
