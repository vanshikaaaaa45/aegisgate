from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import main as main_mod
from app.config import Settings
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def _setup(monkeypatch):
    repo = InMemoryTenantRepo()
    cache = SemanticCache(redis_url="redis://127.0.0.1:59999")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999")

    class FakeRouter:
        async def complete_with_fallback(self, **kwargs):
            return {
                "content": "live-answer",
                "model_used": "openai/gpt-oss-120b",
                "provider": "groq",
                "is_mock": False,
                "usage_estimated": False,
                "fallback_triggered": False,
                "prompt_tokens": 8,
                "completion_tokens": 4,
                "cost_usd": 0.0001,
                "latency_ms": 12.0,
            }

        def get_health_snapshot(self, workspace_id=None):
            return []

        _last_tests = {}

    monkeypatch.setattr(main_mod, "get_repo", lambda: repo)
    monkeypatch.setattr(main_mod, "get_router", lambda: FakeRouter())
    monkeypatch.setattr(main_mod, "get_rate_limiter", lambda: limiter)
    monkeypatch.setattr(main_mod, "get_semantic_cache", lambda: cache)
    return TestClient(main_mod.app), repo


def test_ag001_initial_key_revocation_cannot_bypass_via_legacy_column(monkeypatch):
    client, _ = _setup(monkeypatch)
    hdrs = auth_headers_for(client)
    created = client.post("/api/tenants", headers=hdrs, json={"name": "rev-bypass-app"}).json()
    raw_key = created["raw_api_key"]
    keys = client.get("/api/keys", headers=hdrs).json()["keys"]
    assert len(keys) == 1
    kid = keys[0]["id"]

    # Revoke the initial key -> must immediately return 401 on /v1/chat/completions
    rev = client.delete(f"/api/keys/{kid}", headers=hdrs)
    assert rev.status_code == 200
    resp = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": raw_key},
        json={"messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 401


def test_ag002_streaming_cache_hit_returns_sse(monkeypatch):
    client, _ = _setup(monkeypatch)
    hdrs = auth_headers_for(client)
    key = client.post("/api/tenants", headers=hdrs, json={"name": "sse-cache-app"}).json()["raw_api_key"]

    r1 = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={"temperature": 0.0, "messages": [{"role": "user", "content": "hello cache sse"}]},
    )
    assert r1.status_code == 200

    r2 = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={"temperature": 0.0, "stream": True, "messages": [{"role": "user", "content": "hello cache sse"}]},
    )
    assert r2.status_code == 200
    assert "text/event-stream" in r2.headers.get("content-type", "")
    assert "data: [DONE]" in r2.text


def test_ag007_production_rejects_default_jwt_secret():
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        Settings(app_env="production").validate_security_config()


def test_ag008_ag009_server_side_logout_revokes_jwt_and_cookie(monkeypatch):
    client, _ = _setup(monkeypatch)
    reg = client.post(
        "/api/auth/register",
        json={"email": "sess@example.com", "password": "StrongPassword123!", "full_name": "S", "workspace_name": "WS"},
    )
    assert reg.status_code == 201
    assert "aegis_session" in reg.cookies
    token = reg.json()["access_token"]

    me_ok = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me_ok.status_code == 200

    out = client.post("/api/auth/logout", headers={"Authorization": f"Bearer {token}"})
    assert out.status_code == 200

    me_revoked = client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me_revoked.status_code == 401


def test_ag011_ag014_ag016_ag017_ag029_team_models_providers_and_metrics(monkeypatch):
    client, _ = _setup(monkeypatch)
    hdrs_owner = auth_headers_for(client, email="own@example.com")
    me_owner = client.get("/api/auth/me", headers=hdrs_owner).json()

    # Cannot remove last owner
    rem_last = client.delete(f"/api/team/members/{me_owner['user']['id']}", headers=hdrs_owner)
    assert rem_last.status_code == 400

    # OpenAI /v1/models and /api/models/catalog
    v1m = client.get("/v1/models")
    assert v1m.status_code == 200
    assert len(v1m.json()["data"]) >= 3
    cat = client.get("/api/models/catalog", headers=hdrs_owner)
    assert cat.status_code == 200

    # Workspace provider credentials never expose plaintext secret
    up = client.post(
        "/api/providers/credentials",
        headers=hdrs_owner,
        json={"provider": "groq", "api_key": "gsk_super_secret_key_123456"},
    )
    assert up.status_code == 200
    assert "gsk_super_secret_key_123456" not in up.text
    lst = client.get("/api/providers/credentials", headers=hdrs_owner)
    assert lst.status_code == 200
    assert "gsk_super_secret_key_123456" not in lst.text

    # Protected /metrics when metrics_token is configured
    monkeypatch.setattr(main_mod.settings, "metrics_token", "secret-metrics-tok")
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"X-Metrics-Token": "secret-metrics-tok"}).status_code == 200
    monkeypatch.setattr(main_mod.settings, "metrics_token", "")

