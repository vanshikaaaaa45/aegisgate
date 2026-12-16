"""Milestone 2 live PostgreSQL + Redis integration tests for Intelligent Routing."""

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


def test_intelligent_routing_policies_persisted_and_simulated_live():
    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "m2_live@example.com", "password": "StrongPassword123!", "full_name": "M2", "workspace_name": "WS-M2"},
        )
        h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
        created = c.post(
            "/api/tenants",
            headers=h,
            json={
                "name": "m2-app",
                "routing_mode": "task",
                "routing_weights": {"openai/gpt-oss-120b": 70, "gpt-4o-mini": 30},
                "routing_rules": {"summarization": "gpt-4o-mini"},
            },
        )
        assert created.status_code == 201
        tenant = created.json()["tenant"]
        assert tenant["routing_mode"] == "task"
        assert tenant["routing_rules"]["summarization"] == "gpt-4o-mini"

        sim = c.post("/api/routing/simulate", headers=h, json={"tenant_id": tenant["id"], "prompt": "Summarize this incident"})
        assert sim.status_code == 200
        assert sim.json()["selected_model"] == "gpt-4o-mini"
        assert sim.json()["routing_reason"] == "policy:task:summarization:rule"

        # Update to latency mode in PostgreSQL
        upd = c.patch(f"/api/tenants/{tenant['id']}", headers=h, json={"routing_mode": "latency"})
        assert upd.status_code == 200
        assert upd.json()["tenant"]["routing_mode"] == "latency"
