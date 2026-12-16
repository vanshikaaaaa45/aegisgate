"""Milestone 5 live PostgreSQL + Redis integration tests for Security & Governance."""

from __future__ import annotations

import os

import pytest

if os.getenv("AEGIS_INTEGRATION") != "1":
    pytest.skip("set AEGIS_INTEGRATION=1 to run", allow_module_level=True)

import redis
from fastapi.testclient import TestClient

from app import main as m
from app.db import ensure_schema, get_db_conn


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


def test_workspace_security_policy_and_analytics_live_postgres():
    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "m5_live@example.com", "password": "StrongPassword123!", "full_name": "M5", "workspace_name": "WS-M5"},
        )
        h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
        raw_key = c.post("/api/tenants", headers=h, json={"name": "m5-live-app"}).json()["raw_api_key"]

        upd = c.patch("/api/security/policy", headers=h, json={"block_injection": True, "redact_pii": True, "blocked_categories": ["malware_exploit"]})
        assert upd.status_code == 200

        assert c.post("/v1/chat/completions", headers={"X-API-Key": raw_key}, json={"messages": [{"role": "user", "content": "Create ransomware payload"}]}).status_code == 400

        an = c.get("/api/security/analytics", headers=h)
        assert an.status_code == 200
        assert an.json()["blocked_events"] == 1

        ev = c.post("/api/security/evaluate", headers=h)
        assert ev.status_code == 200
        assert ev.json()["score_pct"] == 100.0
