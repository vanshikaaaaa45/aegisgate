"""Phase 3 tests: FastMCP tools, LangGraph FinOps agent, LLM-as-a-Judge, and HITL policy updates."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import main as main_module
from app.config import Settings
from app.finops_agent import ApproveRecommendationRequest, FinOpsRunner
from app.providers import ProviderRouter
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def test_finops_mcp_tools_and_hitl_policy_update(monkeypatch):
    repo = InMemoryTenantRepo()
    router = ProviderRouter(settings=Settings(groq_api_key="", openai_api_key="", allow_dev_mock_mode=True))
    cache = SemanticCache(redis_url="redis://127.0.0.1:16399")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:16399")
    finops = FinOpsRunner(repo=repo, router=router, settings=Settings(groq_api_key=""))

    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    monkeypatch.setattr(main_module, "get_finops_runner", lambda: finops)

    client = TestClient(main_module.app)
    hdrs = auth_headers_for(client)

    # 1. Verify FastMCP exposes all 5 operational tools
    tools_resp = client.get("/api/mcp/tools", headers=hdrs)
    assert tools_resp.status_code == 200
    assert tools_resp.json()["count"] == 5

    # 2. Create tenant in 'quality' mode and generate a couple of requests
    created = client.post(
        "/api/tenants",
        headers=hdrs,
        json={"name": "finops-app", "routing_mode": "quality", "cache_threshold": 0.92},
    ).json()
    tid = created["tenant"]["id"]
    key = created["raw_api_key"]

    client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={"messages": [{"role": "user", "content": "Explain Kubernetes pods"}]},
    )

    # 3. Trigger LangGraph FinOps Agent -> pauses at awaiting_approval
    rec = client.post("/api/finops/analyze", headers=hdrs, json={"tenant_id": tid}).json()
    assert rec["status"] == "awaiting_approval"
    assert len(rec["mcp_tool_calls"]) == 5
    assert rec["quality_score"] >= 0.85
    assert rec["projected_savings_pct"] > 0

    # Policy must NOT be mutated before approval
    assert repo.tenants[tid]["routing_mode"] == "quality"

    # 4. Approve recommendation -> resumes LangGraph and updates live tenant policy!
    approved = client.post(
        f"/api/finops/recommendations/{rec['id']}/approve",
        headers=hdrs,
        json={"decision": "approved", "comment": "Looks safe — apply cost optimization"},
    ).json()
    assert approved["status"] == "approved"
    assert repo.tenants[tid]["routing_mode"] == rec["proposed_policy"]["routing_mode"]
    assert repo.tenants[tid]["cache_threshold"] == rec["proposed_policy"]["cache_threshold"]


def test_finops_rejection_leaves_tenant_policy_unchanged(monkeypatch):
    repo = InMemoryTenantRepo()
    router = ProviderRouter(settings=Settings(groq_api_key=""))
    finops = FinOpsRunner(repo=repo, router=router, settings=Settings(groq_api_key=""))

    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_finops_runner", lambda: finops)

    client = TestClient(main_module.app)
    hdrs = auth_headers_for(client, email="vip@aegis.test")
    created = client.post(
        "/api/tenants",
        headers=hdrs,
        json={"name": "vip-app", "routing_mode": "quality", "cache_threshold": 0.95},
    ).json()
    tid = created["tenant"]["id"]

    rec = client.post("/api/finops/analyze", headers=hdrs, json={"tenant_id": tid}).json()
    rejected = client.post(
        f"/api/finops/recommendations/{rec['id']}/approve",
        headers=hdrs,
        json={"decision": "rejected", "comment": "Keep quality mode for VIP tenant"},
    ).json()
    assert rejected["status"] == "rejected"
    assert repo.tenants[tid]["routing_mode"] == "quality"
    assert repo.tenants[tid]["cache_threshold"] == 0.95

