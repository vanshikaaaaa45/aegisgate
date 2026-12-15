from __future__ import annotations

from fastapi.testclient import TestClient

from app import main as main_mod
from app.finops_agent import FinOpsRunner
from app.providers import ProviderRouter
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def test_finops_evidence_before_after_duplicate_and_restart_durability(monkeypatch):
    repo = InMemoryTenantRepo()
    router = ProviderRouter()
    runner = FinOpsRunner(repo=repo, router=router)
    cache = SemanticCache(redis_url="redis://127.0.0.1:59999")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999")

    monkeypatch.setattr(main_mod, "get_repo", lambda: repo)
    monkeypatch.setattr(main_mod, "get_router", lambda: router)
    monkeypatch.setattr(main_mod, "get_finops_runner", lambda: runner)
    monkeypatch.setattr(main_mod, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_mod, "get_rate_limiter", lambda: limiter)

    client = TestClient(main_mod.app)
    hdrs_a = auth_headers_for(client, email="finops-a@example.com")
    hdrs_b = auth_headers_for(client, email="finops-b@example.com")

    t_a = client.post("/api/tenants", headers=hdrs_a, json={"name": "app-a", "routing_mode": "auto"}).json()["tenant"]
    client.post("/api/tenants", headers=hdrs_b, json={"name": "app-b", "routing_mode": "auto"})

    # 1. Zero traffic -> 0.0% projected savings (insufficient_traffic)
    r0 = client.post("/api/finops/analyze", headers=hdrs_a, json={"tenant_id": t_a["id"]})
    assert r0.status_code == 200
    d0 = r0.json()
    assert d0["projected_savings_pct"] == 0.0
    assert d0["evidence"]["methodology"] == "insufficient_traffic"
    assert d0["before_policy"]["routing_mode"] == "auto"

    # 2. Record real traffic and re-analyze
    repo.record_request(
        tenant_id=t_a["id"],
        model_requested="auto",
        model_used="openai/gpt-oss-120b",
        provider="groq",
        cache_hit=False,
        guardrail_status="passed",
        prompt_tokens=100,
        completion_tokens=100,
        cost_usd=0.00075,
        latency_ms=42.0,
        status="success",
    )
    r1 = client.post("/api/finops/analyze", headers=hdrs_a, json={"tenant_id": t_a["id"]})
    assert r1.status_code == 200
    d1 = r1.json()
    assert d1["projected_savings_pct"] > 0.0
    assert d1["evidence"]["total_requests"] == 1

    # 3. Simulate backend restart before approval (fresh FinOpsRunner with empty MemorySaver)
    fresh_runner = FinOpsRunner(repo=repo, router=router)
    monkeypatch.setattr(main_mod, "get_finops_runner", lambda: fresh_runner)

    # Workspace B cannot approve Workspace A's recommendation
    cross = client.post(
        f"/api/finops/recommendations/{d1['id']}/approve",
        headers=hdrs_b,
        json={"decision": "approved", "comment": "steal"},
    )
    assert cross.status_code == 404

    # Workspace A approves after simulated restart
    app_res = client.post(
        f"/api/finops/recommendations/{d1['id']}/approve",
        headers=hdrs_a,
        json={"decision": "approved", "comment": "Approved after review"},
    )
    assert app_res.status_code == 200
    approved = app_res.json()
    assert approved["status"] == "approved"
    assert approved["approved_by_email"] == "finops-a@example.com"
    assert approved["after_policy"]["routing_mode"] == d1["proposed_policy"]["routing_mode"]

    # 4. Duplicate approval returns 409 Conflict
    dup = client.post(
        f"/api/finops/recommendations/{d1['id']}/approve",
        headers=hdrs_a,
        json={"decision": "approved", "comment": "again"},
    )
    assert dup.status_code == 409
