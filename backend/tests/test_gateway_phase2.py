"""Phase 2 tests: Real gateway behavior, explicit provider errors (no silent mock), connection tests, and SSE streaming."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import main as main_module
from app.config import Settings
from app.providers import ProviderRouter
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def test_unconfigured_provider_returns_503_not_silent_mock(monkeypatch):
    repo = InMemoryTenantRepo()
    # Production default: allow_dev_mock_mode=False
    router = ProviderRouter(settings=Settings(groq_api_key="", openai_api_key="", allow_dev_mock_mode=False))
    cache = SemanticCache(redis_url="redis://127.0.0.1:16399")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:16399")

    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)

    client = TestClient(main_module.app)
    hdrs = auth_headers_for(client, email="prod@aegis.test")
    key = client.post("/api/tenants", headers=hdrs, json={"name": "prod-app"}).json()["raw_api_key"]

    resp = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={"messages": [{"role": "user", "content": "Hello"}]},
    )
    assert resp.status_code == 503
    assert "not configured" in resp.text

    # Provider connection test must also report configured=False, reachable=False (never fake healthy)
    test_res = client.post("/api/providers/groq/test", headers=hdrs).json()
    assert test_res["configured"] is False
    assert test_res["reachable"] is False
    assert test_res["auth_valid"] is False


def test_sse_streaming_and_real_provider_recording(monkeypatch):
    repo = InMemoryTenantRepo()

    async def fake_real_transport(provider, model, messages, temp, max_tok):
        return {
            "content": "Streaming works cleanly",
            "prompt_tokens": 12,
            "completion_tokens": 3,
            "provider": "groq",
            "is_mock": False,
        }

    router = ProviderRouter(settings=Settings(groq_api_key="gsk_fake_for_transport"), transport_fn=fake_real_transport)
    cache = SemanticCache(redis_url="redis://127.0.0.1:16399")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:16399")

    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)

    client = TestClient(main_module.app)
    hdrs = auth_headers_for(client, email="stream@aegis.test")
    key = client.post("/api/tenants", headers=hdrs, json={"name": "stream-app"}).json()["raw_api_key"]

    # Non-streaming records is_mock=False and real provider='groq'
    r = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={"messages": [{"role": "user", "content": "Say hi"}]},
    )
    assert r.status_code == 200
    assert r.json()["aegis"]["provider"] == "groq"
    assert r.json()["aegis"]["is_mock"] is False

    # Streaming returns text/event-stream OpenAI chunks + [DONE]
    sr = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={"messages": [{"role": "user", "content": "Stream something new"}], "stream": True},
    )
    assert sr.status_code == 200
    assert "text/event-stream" in sr.headers["content-type"]
    assert "chat.completion.chunk" in sr.text
    assert "data: [DONE]" in sr.text

