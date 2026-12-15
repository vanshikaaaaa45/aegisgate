"""Phase 1 Security Foundation tests: Auth, RBAC, Workspace Isolation, API Keys, Audit Logs."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app import main as main_module
from app.auth import create_access_token
from app.config import Settings
from app.finops_agent import FinOpsRunner
from app.providers import ProviderRouter
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo


def _setup(monkeypatch):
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
    return TestClient(main_module.app), repo


def test_unauthenticated_management_endpoints_blocked(monkeypatch):
    client, _ = _setup(monkeypatch)
    for method, path in [
        ("GET", "/api/auth/me"),
        ("GET", "/api/tenants"),
        ("POST", "/api/tenants"),
        ("GET", "/api/keys"),
        ("GET", "/api/analytics/summary"),
        ("GET", "/api/analytics/timeseries"),
        ("GET", "/api/requests/recent"),
        ("GET", "/api/guardrails/events"),
        ("GET", "/api/audit-logs"),
        ("GET", "/api/team/members"),
        ("POST", "/api/finops/analyze"),
    ]:
        r = client.request(method, path)
        assert r.status_code == 401, f"{method} {path} returned {r.status_code}"


def test_register_login_invalid_password_and_expired_jwt(monkeypatch):
    client, _ = _setup(monkeypatch)

    reg = client.post(
        "/api/auth/register",
        json={"email": "alice@corp.io", "password": "Password123!", "full_name": "Alice", "workspace_name": "Alice Org"},
    )
    assert reg.status_code == 201
    data = reg.json()
    assert data["role"] == "owner"

    # Duplicate email -> 409
    dup = client.post("/api/auth/register", json={"email": "alice@corp.io", "password": "Password123!"})
    assert dup.status_code == 409

    # Wrong password -> 401
    bad_pw = client.post("/api/auth/login", json={"email": "alice@corp.io", "password": "WrongPassword"})
    assert bad_pw.status_code == 401

    # Valid login -> 200
    ok = client.post("/api/auth/login", json={"email": "alice@corp.io", "password": "Password123!"})
    assert ok.status_code == 200
    assert ok.json()["access_token"]

    # Expired JWT -> 401
    expired = create_access_token(
        user_id=data["user"]["id"],
        email="alice@corp.io",
        workspace_id=data["workspace"]["id"],
        role="owner",
        ttl_seconds=-10,
    )
    assert client.get("/api/tenants", headers={"Authorization": f"Bearer {expired}"}).status_code == 401


def test_cross_tenant_workspace_isolation(monkeypatch):
    client, _ = _setup(monkeypatch)

    ws_a = client.post("/api/auth/register", json={"email": "a@org.io", "password": "Password123!", "workspace_name": "Org A"}).json()
    ws_b = client.post("/api/auth/register", json={"email": "b@org.io", "password": "Password123!", "workspace_name": "Org B"}).json()
    hdr_a = {"Authorization": f"Bearer {ws_a['access_token']}"}
    hdr_b = {"Authorization": f"Bearer {ws_b['access_token']}"}

    # Org A creates tenant A & sends a request + runs FinOps
    t_a = client.post("/api/tenants", headers=hdr_a, json={"name": "app-a"}).json()
    tid_a = t_a["tenant"]["id"]
    key_a = t_a["raw_api_key"]
    assert client.post("/v1/chat/completions", headers={"X-API-Key": key_a}, json={"messages": [{"role": "user", "content": "hi"}]}).status_code == 200
    rec_a = client.post("/api/finops/analyze", headers=hdr_a, json={"tenant_id": tid_a}).json()

    # Org B cannot see or mutate Org A's tenants, keys, analytics, logs, or FinOps recs
    assert client.get("/api/tenants", headers=hdr_b).json()["count"] == 0
    assert client.patch(f"/api/tenants/{tid_a}", headers=hdr_b, json={"routing_mode": "cost"}).status_code == 404
    assert client.delete(f"/api/tenants/{tid_a}", headers=hdr_b).status_code == 404
    assert client.get("/api/analytics/summary", headers=hdr_b, params={"tenant_id": tid_a}).status_code == 403
    assert client.get("/api/requests/recent", headers=hdr_b, params={"tenant_id": tid_a}).status_code == 403
    assert client.get("/api/guardrails/events", headers=hdr_b, params={"tenant_id": tid_a}).status_code == 403
    assert client.post("/api/keys", headers=hdr_b, json={"tenant_id": tid_a, "name": "steal"}).status_code == 403
    assert client.post(f"/api/finops/recommendations/{rec_a['id']}/approve", headers=hdr_b, json={"decision": "approved"}).status_code == 404
    # Forged X-Workspace-Id header -> 403
    assert client.get("/api/tenants", headers={**hdr_b, "X-Workspace-Id": ws_a["workspace"]["id"]}).status_code == 403


def test_rbac_developer_cannot_mutate_and_key_rotation_revocation(monkeypatch):
    client, _ = _setup(monkeypatch)

    owner = client.post("/api/auth/register", json={"email": "owner@corp.io", "password": "Password123!", "workspace_name": "Corp"}).json()
    dev = client.post("/api/auth/register", json={"email": "dev@corp.io", "password": "Password123!", "workspace_name": "DevPersonal"}).json()
    hdr_owner = {"Authorization": f"Bearer {owner['access_token']}"}

    # Owner adds dev@corp.io as 'developer' to Corp workspace
    add = client.post("/api/team/members", headers=hdr_owner, json={"email": "dev@corp.io", "role": "developer"})
    assert add.status_code == 201

    # Dev logs into Corp workspace
    dev_login = client.post("/api/auth/login", json={"email": "dev@corp.io", "password": "Password123!", "workspace_id": owner["workspace"]["id"]}).json()
    hdr_dev = {"Authorization": f"Bearer {dev_login['access_token']}"}
    assert dev_login["role"] == "developer"

    # Developer can read tenants, but gets 403 on creating tenant, creating key, or adding team members
    assert client.get("/api/tenants", headers=hdr_dev).status_code == 200
    assert client.post("/api/tenants", headers=hdr_dev, json={"name": "dev-app"}).status_code == 403
    assert client.post("/api/team/members", headers=hdr_dev, json={"email": "x@y.com", "role": "admin"}).status_code == 403

    # Owner creates tenant + dedicated key -> rotates -> revokes -> checks audit logs
    t = client.post("/api/tenants", headers=hdr_owner, json={"name": "prod-app"}).json()
    tid = t["tenant"]["id"]
    k_res = client.post("/api/keys", headers=hdr_owner, json={"tenant_id": tid, "name": "ci-key", "scopes": ["chat:completions"]})
    assert k_res.status_code == 201
    kid = k_res.json()["api_key"]["id"]
    raw1 = k_res.json()["raw_api_key"]

    assert client.post("/v1/chat/completions", headers={"X-API-Key": raw1}, json={"messages": [{"role": "user", "content": "ping"}]}).status_code == 200

    # Rotate key -> old key fails (401), new key works (200)
    rot = client.post(f"/api/keys/{kid}/rotate", headers=hdr_owner)
    assert rot.status_code == 200
    raw2 = rot.json()["raw_api_key"]
    kid2 = rot.json()["api_key"]["id"]
    assert client.post("/v1/chat/completions", headers={"X-API-Key": raw1}, json={"messages": [{"role": "user", "content": "ping"}]}).status_code == 401
    assert client.post("/v1/chat/completions", headers={"X-API-Key": raw2}, json={"messages": [{"role": "user", "content": "ping"}]}).status_code == 200

    # Revoke new key -> fails (401)
    assert client.delete(f"/api/keys/{kid2}", headers=hdr_owner).status_code == 200
    assert client.post("/v1/chat/completions", headers={"X-API-Key": raw2}, json={"messages": [{"role": "user", "content": "ping"}]}).status_code == 401

    # Expired key -> fails (401)
    exp_k = client.post(
        "/api/keys",
        headers=hdr_owner,
        json={"tenant_id": tid, "name": "expired-key", "expires_at": (datetime.now(timezone.utc) - timedelta(minutes=5)).isoformat()},
    ).json()["raw_api_key"]
    assert client.post("/v1/chat/completions", headers={"X-API-Key": exp_k}, json={"messages": [{"role": "user", "content": "ping"}]}).status_code == 401

    # Admin audit logs recorded all actions
    audits = client.get("/api/audit-logs", headers=hdr_owner).json()["logs"]
    actions = [a["action"] for a in audits]
    for expected in ("user.registered", "team.member_updated", "tenant.created", "api_key.created", "api_key.rotated", "api_key.revoked"):
        assert expected in actions

