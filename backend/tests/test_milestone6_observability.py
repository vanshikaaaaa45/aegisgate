"""Milestone 6 unit tests: W3C traceparent propagation, OTel spans, trace lookup, observability overview."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import main as main_module
from app.otel import parse_or_create_trace_id
from app.providers import ProviderRouter
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def _setup(monkeypatch):
    repo = InMemoryTenantRepo()
    cache = SemanticCache(redis_url="redis://127.0.0.1:59999")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999")

    async def _ok(provider, model, messages, temp, max_tok):
        return {"content": "traced ok", "prompt_tokens": 12, "completion_tokens": 8, "provider": provider}

    router = ProviderRouter(transport_fn=_ok)
    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    return TestClient(main_module.app), repo


def test_traceparent_propagation_spans_and_trace_lookup(monkeypatch):
    client, _ = _setup(monkeypatch)
    h_a = auth_headers_for(client, email="m6_a@aegis.test")
    h_b = auth_headers_for(client, email="m6_b@aegis.test")
    raw_key = client.post("/api/tenants", headers=h_a, json={"name": "m6-app"}).json()["raw_api_key"]

    trace_id = "0123456789abcdef0123456789abcdef"
    r = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": raw_key, "traceparent": f"00-{trace_id}-1111222233334444-01"},
        json={"messages": [{"role": "user", "content": "Trace me"}]},
    )
    assert r.status_code == 200
    assert r.headers.get("X-Trace-Id") == trace_id
    assert trace_id in (r.headers.get("traceparent") or "")
    body = r.json()
    req_id = body["aegis"]["request_id"]
    assert body["aegis"]["trace_id"] == trace_id

    tr = client.get(f"/api/observability/traces/{req_id}", headers=h_a)
    assert tr.status_code == 200
    tdata = tr.json()
    assert tdata["trace_id"] == trace_id
    span_names = [s["name"] for s in tdata["trace_spans"]]
    assert "gateway.guardrails" in span_names
    assert "gateway.upstream" in span_names

    # Cross-workspace isolation
    assert client.get(f"/api/observability/traces/{req_id}", headers=h_b).status_code == 404


def test_observability_overview_and_otel_helper(monkeypatch):
    tid, pspan = parse_or_create_trace_id("invalid-header")
    assert len(tid) == 32
    assert pspan == ""

    client, _ = _setup(monkeypatch)
    h = auth_headers_for(client, email="m6_ov@aegis.test")
    raw_key = client.post("/api/tenants", headers=h, json={"name": "m6-ov-app"}).json()["raw_api_key"]
    client.post("/v1/chat/completions", headers={"X-API-Key": raw_key}, json={"messages": [{"role": "user", "content": "hi"}]})

    ov = client.get("/api/observability/overview?window_hours=24", headers=h)
    assert ov.status_code == 200
    assert ov.json()["total_requests"] == 1
