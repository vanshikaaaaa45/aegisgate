"""Run 3 unit tests: bounded metrics, cache prompt hashing, purge partial failure, and FinOps savings."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import main as main_module
from app.finops_agent import _heuristic_finops_proposal
from app.providers import ProviderRouter
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def _setup(monkeypatch):
    repo = InMemoryTenantRepo()
    cache = SemanticCache(redis_url="redis://127.0.0.1:59999")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999")

    async def _ok(provider, model, messages, temp, max_tok):
        return {"content": "ok", "prompt_tokens": 10, "completion_tokens": 5, "provider": provider}

    router = ProviderRouter(transport_fn=_ok)
    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    return TestClient(main_module.app), repo, cache


def test_metrics_scrape_has_no_arbitrary_client_model_labels(monkeypatch):
    client, _, _ = _setup(monkeypatch)
    hdrs = auth_headers_for(client, email="met@aegis.test")
    key = client.post("/api/tenants", headers=hdrs, json={"name": "met-app"}).json()["raw_api_key"]

    arbitrary = "client-injected-arbitrary-model-999"
    r = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={"model": arbitrary, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert r.status_code == 400

    scrape = client.get("/metrics")
    assert scrape.status_code == 200
    assert arbitrary not in scrape.text


def test_cache_hash_prompts_only_and_disabled_preview_leave_no_prompt_text():
    c = SemanticCache(redis_url="redis://127.0.0.1:59999", hash_prompts_only=True)
    c.store(
        tenant_id="t1",
        prompt="secret user prompt text",
        response_text="answer",
        model_used="openai/gpt-oss-20b",
        provider="groq",
        prompt_tokens=5,
        completion_tokens=3,
        cost_saved_usd=0.0001,
    )
    stored = c._local_cache["t1"][0]
    assert stored["prompt"] == ""
    assert len(stored["prompt_sha256"]) == 64

    c2 = SemanticCache(redis_url="redis://127.0.0.1:59999", hash_prompts_only=False)
    c2.store(
        tenant_id="t2",
        prompt="another secret prompt",
        response_text="answer",
        model_used="openai/gpt-oss-20b",
        provider="groq",
        prompt_tokens=5,
        completion_tokens=3,
        cost_saved_usd=0.0001,
        store_prompt_text=False,
    )
    assert c2._local_cache["t2"][0]["prompt"] == ""


def test_purge_partial_failure_returns_failures_and_writes_audit(monkeypatch):
    client, repo, cache = _setup(monkeypatch)
    hdrs = auth_headers_for(client, email="purge@aegis.test")
    client.post("/api/tenants", headers=hdrs, json={"name": "purge-app"})

    def _boom(*a, **kw):
        raise RuntimeError("redis unreachable")

    monkeypatch.setattr(cache, "clear", _boom)
    r = client.post("/api/privacy/purge?retention_days=7", headers=hdrs)
    assert r.status_code == 207
    body = r.json()
    assert body["status"] == "partial_failure"
    assert any("cache_clear_failed" in f for f in body["failures"])
    assert any(a["action"] == "privacy.logs_purged" for a in repo.audit_logs)


def test_finops_savings_withholds_dollar_estimate_under_50_requests_and_computes_over_50():
    base_tel = {
        "cache": {"cache_hit_rate_pct": 10.0},
        "guardrails": {"count": 0},
        "health": {"circuits": []},
        "tenants": {"tenants": [{"routing_mode": "quality", "cache_threshold": 0.90, "fallback_model": "openai/gpt-oss-20b"}]},
    }
    p_small, ev_small = _heuristic_finops_proposal(
        {**base_tel, "spend": {"total_requests": 10, "total_cost_usd": 0.50, "by_model": [{"model": "gpt-4o", "tokens": 10000, "cost_usd": 0.50}]}},
        1.0,
    )
    assert ev_small["insufficient_sample"] is True
    assert ev_small["projected_savings_usd"] is None

    p_big, ev_big = _heuristic_finops_proposal(
        {**base_tel, "spend": {"total_requests": 60, "total_cost_usd": 0.50, "by_model": [{"model": "gpt-4o", "tokens": 100000, "cost_usd": 0.50}]}},
        1.0,
    )
    assert ev_big["insufficient_sample"] is False
    assert ev_big["projected_savings_usd"] > 0.0
    assert ev_big["is_estimate"] is True
    assert p_big.projected_savings_pct > 0.0


def test_output_pii_and_secret_redaction_and_provider_delete(monkeypatch):
    from app.guardrails import sanitize_output

    redacted, found = sanitize_output("Contact alice@example.com with key gsk_1234567890abcdef1234")
    assert "alice@example.com" not in redacted
    assert "gsk_1234567890abcdef1234" not in redacted
    assert "email" in found and "secret_key" in found

    client, repo, _ = _setup(monkeypatch)
    hdrs = auth_headers_for(client, email="pdel@aegis.test")
    # Simulate delete_workspace_provider on repo
    called = []
    monkeypatch.setattr(repo, "delete_workspace_provider", lambda ws, prov: called.append((ws, prov)) or True, raising=False)
    r_del = client.delete("/api/providers/credentials/groq", headers=hdrs)
    assert r_del.status_code == 200
    assert r_del.json() == {"status": "deleted", "provider": "groq"}
    assert len(called) == 1
    assert any(a["action"] == "provider.credential_deleted" for a in repo.audit_logs)
