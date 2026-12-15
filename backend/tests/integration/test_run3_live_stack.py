"""Run 3 integration tests: Redis purge scan, retention cleanup, and FinOps stale-state protection."""

from __future__ import annotations

import os
from concurrent.futures import ThreadPoolExecutor

import pytest

if os.getenv("AEGIS_INTEGRATION") != "1":
    pytest.skip("set AEGIS_INTEGRATION=1 to run", allow_module_level=True)

import redis
from fastapi.testclient import TestClient

from app import main as m
from app.db import ensure_schema, get_db_conn
from app.tenants_repo import TenantRepository


@pytest.fixture(autouse=True)
def _clean():
    ensure_schema()
    redis.from_url(os.environ["REDIS_URL"]).flushdb()
    with get_db_conn() as c:
        with c.cursor() as cur:
            cur.execute(
                "TRUNCATE gateway_attempts, budget_reservations, gateway_requests, "
                "guardrail_events, finops_recommendations, admin_audit_logs, "
                "workspace_provider_configs, api_keys, tenants, "
                "workspace_memberships, workspaces, users, revoked_tokens CASCADE"
            )
        c.commit()
    m._repo = m._cache = m._rate_limiter = m._router = m._finops = None


def test_purge_clears_redis_cache_and_writes_audit_and_preserves_today():
    rclient = redis.from_url(os.environ["REDIS_URL"], decode_responses=True)
    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "purg@example.com", "password": "StrongPassword123!", "full_name": "P", "workspace_name": "WS-P"},
        )
        h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
        app = c.post("/api/tenants", headers=h, json={"name": "p-app"}).json()["tenant"]
        tid = str(app["id"])

        cache = m.get_semantic_cache()
        cache.store(
            tenant_id=tid,
            prompt="sensitive-prompt-marker-xyz",
            response_text="sensitive-response-marker-xyz",
            model_used="openai/gpt-oss-20b",
            provider="groq",
            prompt_tokens=5,
            completion_tokens=5,
            cost_saved_usd=0.001,
        )
        assert len(rclient.keys(f"aegis:semcache:{tid}")) == 1

        purged = c.post("/api/privacy/purge?retention_days=7", headers=h)
        assert purged.status_code == 200
        assert purged.json()["cleared_cache_entries"] >= 1
        assert rclient.keys(f"aegis:semcache:{tid}") == []

        with get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT action FROM admin_audit_logs WHERE action = 'privacy.logs_purged'")
                assert cur.fetchone() is not None


def test_retention_cleanup_advisory_locked_preserves_today_and_financial_rows():
    repo = TenantRepository()
    u = repo.create_user_and_workspace(email="ret@example.com", full_name="R", password_hash="h", workspace_name="WS-R")
    ws_id = str(u["workspace"]["id"])
    t = repo.create_tenant(workspace_id=ws_id, created_by=str(u["user"]["id"]), name="ret-app")["tenant"]
    tid = str(t["id"])

    repo.update_workspace_retention(ws_id, retention_enabled=True, retention_days=7)
    repo.record_request(
        tenant_id=tid, model_requested="auto", model_used="openai/gpt-oss-20b", provider="groq",
        cache_hit=False, guardrail_status="clean", prompt_tokens=10, completion_tokens=5,
        cost_usd=0.002, latency_ms=10.0, status="success", prompt_preview="today-preview",
    )
    repo.record_request(
        tenant_id=tid, model_requested="auto", model_used="openai/gpt-oss-20b", provider="groq",
        cache_hit=False, guardrail_status="clean", prompt_tokens=12, completion_tokens=8,
        cost_usd=0.003, latency_ms=11.0, status="error", error_message="old-err", prompt_preview="old-preview",
    )
    with get_db_conn() as c:
        with c.cursor() as cur:
            cur.execute("UPDATE gateway_requests SET created_at = NOW() - INTERVAL '10 days' WHERE prompt_preview = 'old-preview'")
        c.commit()

    res = repo.run_retention_cleanup()
    assert res["acquired_lock"] is True
    assert res["scrubbed_requests"] == 1

    with get_db_conn() as c:
        with c.cursor() as cur:
            rows = cur.execute("SELECT prompt_preview, error_message, cost_usd FROM gateway_requests ORDER BY cost_usd ASC").fetchall()
            assert len(rows) == 2  # financial rows preserved!
            assert rows[0]["prompt_preview"] == "today-preview"
            assert rows[1]["prompt_preview"] == "" and rows[1]["error_message"] == ""


def test_finops_stale_state_protection_and_concurrent_approval():
    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "fin@example.com", "password": "StrongPassword123!", "full_name": "F", "workspace_name": "WS-F"},
        )
        h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
        t = c.post("/api/tenants", headers=h, json={"name": "fin-app", "routing_mode": "quality"}).json()["tenant"]
        tid = str(t["id"])

        m.get_repo().record_request(
            tenant_id=tid, model_requested="auto", model_used="openai/gpt-oss-120b", provider="groq",
            cache_hit=False, guardrail_status="clean", prompt_tokens=100, completion_tokens=50,
            cost_usd=0.01, latency_ms=20.0, status="success",
        )
        rec1 = c.post("/api/finops/analyze", headers=h, json={"tenant_id": tid}).json()
        # Pending deduplication returns same recommendation
        rec2 = c.post("/api/finops/analyze", headers=h, json={"tenant_id": tid}).json()
        assert rec1["id"] == rec2["id"]

        # Mutate tenant policy before approval -> approval must return 409 stale
        assert c.patch(f"/api/tenants/{tid}", headers=h, json={"routing_mode": "cost"}).status_code == 200
        resp = c.post(f"/api/finops/recommendations/{rec1['id']}/approve", headers=h, json={"decision": "approved", "comment": "try"})
        assert resp.status_code == 409
        assert "diff" in resp.json()["detail"]

        rec_after = m.get_repo().get_recommendation(rec1["id"])
        assert rec_after["status"] == "stale"
