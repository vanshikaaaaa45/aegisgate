"""Milestone 7 unit tests: evaluation datasets, model comparison, latency/cost benchmarks, regression."""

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

    async def _eval_transport(provider, model, messages, temp, max_tok):
        text = messages[-1]["content"]
        if model == "openai/gpt-oss-120b" and "BROKEN" not in text:
            return {"content": "AegisGate is an LLM gateway with caching", "prompt_tokens": 20, "completion_tokens": 10, "provider": provider}
        return {"content": "unrelated answer", "prompt_tokens": 20, "completion_tokens": 10, "provider": provider}

    router = ProviderRouter(transport_fn=_eval_transport)
    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    return TestClient(main_module.app), repo


def test_eval_dataset_crud_benchmark_and_regression_detection(monkeypatch):
    client, _ = _setup(monkeypatch)
    h = auth_headers_for(client, email="m7_eval@aegis.test")

    ds = client.post(
        "/api/evals/datasets",
        headers=h,
        json={
            "name": "Gateway QA",
            "cases": [{"prompt": "What is AegisGate?", "expected_keywords": ["gateway", "caching"]}],
        },
    )
    assert ds.status_code == 201
    ds_id = ds.json()["id"]

    # Baseline run across 2 models
    run1 = client.post(
        "/api/evals/runs",
        headers=h,
        json={"dataset_id": ds_id, "models": ["openai/gpt-oss-120b", "gpt-4o-mini"]},
    )
    assert run1.status_code == 201
    r1_data = run1.json()
    assert r1_data["regression_detected"] is False
    by_mod = {m["model"]: m for m in r1_data["report"]["models"]}
    assert by_mod["openai/gpt-oss-120b"]["quality_score_pct"] == 100.0
    assert by_mod["gpt-4o-mini"]["quality_score_pct"] == 0.0
    assert by_mod["openai/gpt-oss-120b"]["avg_latency_ms"] >= 0
    assert by_mod["openai/gpt-oss-120b"]["total_cost_usd"] > 0

    # Prompt change that causes regression -> regression_detected=True
    pt = client.post(
        "/api/prompts",
        headers=h,
        json={"name": "Broken Prompt", "content": "BROKEN {{input}}"},
    ).json()
    run2 = client.post(
        "/api/evals/runs",
        headers=h,
        json={
            "dataset_id": ds_id,
            "models": ["openai/gpt-oss-120b"],
            "prompt_template_id": pt["id"],
            "baseline_run_id": r1_data["id"],
        },
    )
    assert run2.status_code == 201
    assert run2.json()["regression_detected"] is True
    assert client.get(f"/api/evals/runs/{r1_data['id']}", headers=h).status_code == 200


def test_eval_rbac_and_cross_workspace_isolation(monkeypatch):
    client, _ = _setup(monkeypatch)
    h_a = auth_headers_for(client, email="m7_a@aegis.test")
    h_b = auth_headers_for(client, email="m7_b@aegis.test")
    ds_id = client.post(
        "/api/evals/datasets",
        headers=h_a,
        json={"name": "WS-A Eval", "cases": [{"prompt": "hi", "expected_keywords": ["gateway"]}]},
    ).json()["id"]

    assert client.post("/api/evals/runs", headers=h_b, json={"dataset_id": ds_id, "models": ["openai/gpt-oss-120b"]}).status_code == 404
    assert client.delete(f"/api/evals/datasets/{ds_id}", headers=h_b).status_code == 404

    client.post("/api/auth/register", json={"email": "m7_dev@aegis.test", "password": "StrongPassword123!", "full_name": "D", "workspace_name": "WS-D"})
    client.post("/api/team/members", headers=h_a, json={"email": "m7_dev@aegis.test", "role": "developer"})
    ws_id = client.get("/api/auth/me", headers=h_a).json()["workspace"]["id"]
    dev_tok = client.post("/api/auth/login", json={"email": "m7_dev@aegis.test", "password": "StrongPassword123!", "workspace_id": ws_id}).json()["access_token"]
    h_dev = {"Authorization": f"Bearer {dev_tok}"}
    assert client.post("/api/evals/datasets", headers=h_dev, json={"name": "Nope", "cases": [{"prompt": "hi"}]}).status_code == 403
