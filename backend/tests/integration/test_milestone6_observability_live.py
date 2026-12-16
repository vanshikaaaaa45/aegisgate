"""Milestone 6 live PostgreSQL + Redis integration tests for LLM Observability."""

from __future__ import annotations

import os

import pytest

if os.getenv("AEGIS_INTEGRATION") != "1":
    pytest.skip("set AEGIS_INTEGRATION=1 to run", allow_module_level=True)

import redis
from fastapi.testclient import TestClient

from app import main as m
from app.db import ensure_schema, get_db_conn
from tests.integration.test_run2_live_stack import two_stubs  # noqa: F401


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


def test_observability_trace_spans_and_availability_live_postgres(two_stubs):
    url1, url2, calls1, calls2 = two_stubs
    calls1.clear()
    calls2.clear()

    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "m6_live@example.com", "password": "StrongPassword123!", "full_name": "M6", "workspace_name": "WS-M6"},
        )
        h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
        c.post("/api/providers/credentials", headers=h, json={"provider": "groq", "api_key": "k1", "base_url": url1, "is_enabled": True})
        c.post("/api/providers/credentials", headers=h, json={"provider": "openai", "api_key": "k2", "base_url": url2, "is_enabled": True})

        key = c.post(
            "/api/tenants",
            headers=h,
            json={"name": "m6-app", "primary_model": "openai/gpt-oss-120b", "fallback_model": "gpt-4o-mini", "routing_mode": "quality"},
        ).json()["raw_api_key"]

        trace_id = "abcdef0123456789abcdef0123456789"
        resp = c.post(
            "/v1/chat/completions",
            headers={"X-API-Key": key, "traceparent": f"00-{trace_id}-9999888877776666-01"},
            json={"messages": [{"role": "user", "content": "Analyze system observability"}]},
        )
        assert resp.status_code == 200
        req_id = resp.json()["aegis"]["request_id"]

        tr = c.get(f"/api/observability/traces/{req_id}", headers=h)
        assert tr.status_code == 200
        tdata = tr.json()
        assert tdata["trace_id"] == trace_id
        assert len(tdata["trace_spans"]) >= 2
        assert len(tdata["attempts"]) == 2

        ov = c.get("/api/observability/overview?window_hours=24", headers=h)
        assert ov.status_code == 200
        odata = ov.json()
        assert odata["total_requests"] == 1
        assert odata["fallback_requests"] == 1
        assert len(odata["provider_availability"]) == 2
        assert len(odata["error_classification"]) >= 1
