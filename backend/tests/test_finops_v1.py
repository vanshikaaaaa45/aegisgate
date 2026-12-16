"""FinOps v1 unit tests: summary, atomic revert, RBAC, workspace isolation, and fallback reconciliation."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import main as main_module
from app.finops_agent import FinOpsRunner
from app.providers import ProviderRouter
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def _setup(monkeypatch, *, transport_fn=None):
    repo = InMemoryTenantRepo()
    cache = SemanticCache(redis_url="redis://127.0.0.1:59999")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999")

    async def _default_transport(provider, model, messages, temp, max_tok):
        return {"content": "ok", "prompt_tokens": 100, "completion_tokens": 50, "provider": provider}

    router = ProviderRouter(transport_fn=transport_fn or _default_transport)
    finops = FinOpsRunner(repo=repo, router=router)
    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    monkeypatch.setattr(main_module, "get_finops_runner", lambda: finops)
    return TestClient(main_module.app), repo


def test_finops_summary_and_revert_lifecycle_with_rbac_and_isolation(monkeypatch):
    client, repo = _setup(monkeypatch)
    h_a = auth_headers_for(client, email="finops_a@aegis.test")
    h_b = auth_headers_for(client, email="finops_b@aegis.test")

    created = client.post(
        "/api/tenants",
        headers=h_a,
        json={"name": "finops-app", "daily_budget_usd": 10.0, "routing_mode": "auto", "cache_threshold": 0.90},
    ).json()
    tid = created["tenant"]["id"]
    raw_key = created["raw_api_key"]

    # Send 2 gateway requests so spend & requests are recorded
    for _ in range(2):
        r = client.post("/v1/chat/completions", headers={"X-API-Key": raw_key}, json={"messages": [{"role": "user", "content": "hello finops"}]})
        assert r.status_code == 200

    # Verify /api/finops/summary
    summary = client.get("/api/finops/summary?window_days=30", headers=h_a)
    assert summary.status_code == 200
    sdata = summary.json()
    assert sdata["total_daily_budget_usd"] == 10.0
    assert sdata["window_requests"] == 2
    assert sdata["total_today_spent_usd"] > 0
    assert len(sdata["applications"]) == 1
    assert sdata["applications"][0]["tenant_id"] == tid

    # Run FinOps analysis -> approve -> revert
    rec = client.post("/api/finops/analyze", headers=h_a, json={"tenant_id": tid})
    assert rec.status_code == 200
    rec_id = rec.json()["id"]

    # Workspace B cannot see or approve/revert Workspace A's recommendation
    assert client.post(f"/api/finops/recommendations/{rec_id}/approve", headers=h_b, json={"decision": "approved"}).status_code == 404
    assert client.post(f"/api/finops/recommendations/{rec_id}/revert", headers=h_b, json={}).status_code == 404

    # Reverting before approval -> 409
    assert client.post(f"/api/finops/recommendations/{rec_id}/revert", headers=h_a, json={}).status_code == 409

    # Approve -> policy becomes proposed_policy; then Revert -> restores before_policy
    app_res = client.post(f"/api/finops/recommendations/{rec_id}/approve", headers=h_a, json={"decision": "approved"})
    assert app_res.status_code == 200
    assert app_res.json()["status"] == "approved"

    rev_res = client.post(f"/api/finops/recommendations/{rec_id}/revert", headers=h_a, json={"comment": "rollback test"})
    assert rev_res.status_code == 200
    assert rev_res.json()["status"] == "reverted"
    restored_t = repo.get_tenant(tid)
    assert restored_t["routing_mode"] == "auto"
    assert abs(float(restored_t["cache_threshold"]) - 0.90) < 1e-6

    # Audit log contains finops.recommendation_reverted
    logs = client.get("/api/audit-logs", headers=h_a).json()["logs"]
    assert any(l["action"] == "finops.recommendation_reverted" for l in logs)

    # Developer role cannot analyze, approve, or revert
    client.post("/api/auth/register", json={"email": "fin_dev@aegis.test", "password": "StrongPassword123!", "full_name": "Dev", "workspace_name": "DevWS"})
    client.post("/api/team/members", headers=h_a, json={"email": "fin_dev@aegis.test", "role": "developer"})
    ws_a_id = client.get("/api/auth/me", headers=h_a).json()["workspace"]["id"]
    dev_tok = client.post("/api/auth/login", json={"email": "fin_dev@aegis.test", "password": "StrongPassword123!", "workspace_id": ws_a_id}).json()["access_token"]
    h_dev = {"Authorization": f"Bearer {dev_tok}"}
    assert client.post("/api/finops/analyze", headers=h_dev, json={"tenant_id": tid}).status_code == 403
    assert client.post(f"/api/finops/recommendations/{rec_id}/approve", headers=h_dev, json={"decision": "approved"}).status_code == 403
    assert client.post(f"/api/finops/recommendations/{rec_id}/revert", headers=h_dev, json={}).status_code == 403


def test_finops_retry_fallback_and_budget_reconciliation(monkeypatch):
    calls: list[str] = []

    async def _flaky_transport(provider, model, messages, temp, max_tok):
        calls.append(provider)
        if provider == "groq":
            raise RuntimeError("503 Service Unavailable")
        return {"content": "fallback ok", "prompt_tokens": 40, "completion_tokens": 20, "provider": provider}

    client, repo = _setup(monkeypatch, transport_fn=_flaky_transport)
    hdrs = auth_headers_for(client, email="fb_finops@aegis.test")
    raw_key = client.post(
        "/api/tenants",
        headers=hdrs,
        json={"name": "fb-app", "daily_budget_usd": 5.0, "routing_mode": "quality", "fallback_model": "gpt-4o-mini"},
    ).json()["raw_api_key"]

    r = client.post("/v1/chat/completions", headers={"X-API-Key": raw_key}, json={"messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 200
    assert calls[0] == "groq"
    assert len(calls) >= 2
    assert len(repo.requests) == 1
    assert repo.requests[0]["provider"] == "openai"
    assert repo.requests[0]["status"] == "success"
    assert all(res["status"] == "reconciled" for res in repo.reservations.values())
