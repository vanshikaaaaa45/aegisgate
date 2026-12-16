"""Milestone 3 live PostgreSQL + Redis integration tests for FinOps Intelligence."""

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
                "guardrail_events, finops_recommendations, finops_reconciliations, finops_schedule_runs, "
                "admin_audit_logs, workspace_provider_configs, api_keys, tenants, "
                "workspace_memberships, workspaces, users, revoked_tokens CASCADE"
            )
        c.commit()
    m._repo = m._cache = m._rate_limiter = m._router = m._finops = None


def test_finops_intelligence_reconcile_and_schedule_live_postgres():
    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "m3_live@example.com", "password": "StrongPassword123!", "full_name": "M3", "workspace_name": "WS-M3"},
        )
        h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
        c.post("/api/tenants", headers=h, json={"name": "m3-live-app"})

        r_sched = c.post("/api/finops/schedule/run", headers=h)
        assert r_sched.status_code == 200
        assert r_sched.json()["recommendations_created"] == 1

        r_rec = c.post("/api/finops/reconcile", headers=h, json={"provider": "groq", "window_days": 30})
        assert r_rec.status_code == 200
        assert r_rec.json()["status"] == "unsupported"

        r_int = c.get("/api/finops/intelligence?window_days=30", headers=h)
        assert r_int.status_code == 200
        body = r_int.json()
        assert body["forecast"]["is_forecast"] is True
        assert len(body["reconciliations"]) == 1
        assert len(body["schedule_runs"]) == 1
