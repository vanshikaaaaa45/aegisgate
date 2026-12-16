"""Milestone 4 unit tests: persistent prompt CRUD, versioning, rollback, variables, environments, comparison."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import main as main_module
from app.providers import ProviderRouter
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def _setup(monkeypatch):
    repo = InMemoryTenantRepo()
    cache = SemanticCache(redis_url="redis://127.0.0.1:59999")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999")

    async def _ok(provider, model, messages, temp, max_tok):
        return {
            "content": f"reply from {model}: {messages[-1]['content']}",
            "prompt_tokens": 15,
            "completion_tokens": 12,
            "provider": provider,
        }

    router = ProviderRouter(transport_fn=_ok)
    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    return TestClient(main_module.app), repo


def test_prompt_crud_versioning_rollback_and_env_filtering(monkeypatch):
    client, _ = _setup(monkeypatch)
    h = auth_headers_for(client, email="m4_crud@aegis.test")

    c1 = client.post(
        "/api/prompts",
        headers=h,
        json={
            "name": "Support Triage",
            "environment": "production",
            "model": "openai/gpt-oss-120b",
            "content": "Classify {{ticket}} for {{customer}}",
            "commit_note": "v1 initial",
        },
    )
    assert c1.status_code == 201
    tid = c1.json()["id"]
    assert c1.json()["active_version"] == 1
    assert c1.json()["active_variables"] == ["ticket", "customer"]

    c2 = client.post(
        "/api/prompts",
        headers=h,
        json={"name": "Dev Scratch", "environment": "development", "model": "auto", "content": "Test {{msg}}"},
    )
    assert c2.status_code == 201

    assert len(client.get("/api/prompts?environment=production", headers=h).json()["prompts"]) == 1
    assert len(client.get("/api/prompts?environment=development", headers=h).json()["prompts"]) == 1

    v2 = client.post(
        f"/api/prompts/{tid}/versions",
        headers=h,
        json={"model": "gpt-4o-mini", "content": "Triage {{ticket}} urgently", "commit_note": "v2 faster"},
    )
    assert v2.status_code == 200
    assert v2.json()["active_version"] == 2
    assert v2.json()["active_model"] == "gpt-4o-mini"

    rb = client.post(f"/api/prompts/{tid}/rollback", headers=h, json={"version_number": 1})
    assert rb.status_code == 200
    assert rb.json()["active_version"] == 1
    assert rb.json()["active_model"] == "openai/gpt-oss-120b"

    assert client.delete(f"/api/prompts/{tid}", headers=h).status_code == 200
    assert client.get(f"/api/prompts/{tid}", headers=h).status_code == 404


def test_prompt_variable_validation_and_rendering(monkeypatch):
    client, _ = _setup(monkeypatch)
    h = auth_headers_for(client, email="m4_var@aegis.test")
    tid = client.post(
        "/api/prompts",
        headers=h,
        json={"name": "Summarizer", "content": "Summarize {{doc}} in {{style}}"},
    ).json()["id"]

    bad = client.post(f"/api/prompts/{tid}/render", headers=h, json={"variables": {"doc": "notes"}})
    assert bad.status_code == 400
    assert "style" in bad.json()["detail"]

    ok = client.post(f"/api/prompts/{tid}/render", headers=h, json={"variables": {"doc": "notes", "style": "bullets"}})
    assert ok.status_code == 200
    assert ok.json()["rendered_prompt"] == "Summarize notes in bullets"


def test_prompt_comparison_and_rbac_workspace_isolation(monkeypatch):
    client, _ = _setup(monkeypatch)
    h_a = auth_headers_for(client, email="m4_a@aegis.test")
    h_b = auth_headers_for(client, email="m4_b@aegis.test")

    tid = client.post(
        "/api/prompts",
        headers=h_a,
        json={"name": "Compare Prompt", "content": "Explain {{topic}}"},
    ).json()["id"]

    cmp_res = client.post(
        f"/api/prompts/{tid}/compare",
        headers=h_a,
        json={"variables": {"topic": "caching"}, "model_a": "openai/gpt-oss-120b", "model_b": "gpt-4o-mini"},
    )
    assert cmp_res.status_code == 200
    body = cmp_res.json()
    assert "Explain caching" in body["variant_a"]["content"]
    assert "Explain caching" in body["variant_b"]["content"]
    assert body["variant_a"]["model"] == "openai/gpt-oss-120b"
    assert body["variant_b"]["model"] == "gpt-4o-mini"

    # Cross-workspace IDOR rejected
    assert client.get(f"/api/prompts/{tid}", headers=h_b).status_code == 404
    assert client.delete(f"/api/prompts/{tid}", headers=h_b).status_code == 404

    # Developer role cannot mutate prompts
    client.post("/api/auth/register", json={"email": "m4_dev@aegis.test", "password": "StrongPassword123!", "full_name": "D", "workspace_name": "WS-D"})
    client.post("/api/team/members", headers=h_a, json={"email": "m4_dev@aegis.test", "role": "developer"})
    ws_a_id = client.get("/api/auth/me", headers=h_a).json()["workspace"]["id"]
    dev_tok = client.post("/api/auth/login", json={"email": "m4_dev@aegis.test", "password": "StrongPassword123!", "workspace_id": ws_a_id}).json()["access_token"]
    h_dev = {"Authorization": f"Bearer {dev_tok}"}
    assert client.post("/api/prompts", headers=h_dev, json={"name": "Nope", "content": "hi"}).status_code == 403
    assert client.delete(f"/api/prompts/{tid}", headers=h_dev).status_code == 403
