"""Milestone 4 live PostgreSQL + Redis integration tests for Prompt Management."""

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
                "TRUNCATE prompt_template_versions, prompt_templates, gateway_attempts, budget_reservations, gateway_requests, "
                "guardrail_events, finops_recommendations, admin_audit_logs, "
                "workspace_provider_configs, api_keys, tenants, "
                "workspace_memberships, workspaces, users, revoked_tokens CASCADE"
            )
        c.commit()
    m._repo = m._cache = m._rate_limiter = m._router = m._finops = None


def test_prompt_management_crud_versioning_and_rollback_live_postgres():
    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "m4_live@example.com", "password": "StrongPassword123!", "full_name": "M4", "workspace_name": "WS-M4"},
        )
        h = {"Authorization": f"Bearer {reg.json()['access_token']}"}

        created = c.post(
            "/api/prompts",
            headers=h,
            json={"name": "SQL Helper", "environment": "staging", "model": "openai/gpt-oss-120b", "content": "Explain {{query}}"},
        )
        assert created.status_code == 201
        tid = created.json()["id"]

        v2 = c.post(
            f"/api/prompts/{tid}/versions",
            headers=h,
            json={"model": "gpt-4o-mini", "content": "Optimize {{query}} for Postgres", "commit_note": "v2"},
        )
        assert v2.status_code == 200
        assert v2.json()["active_version"] == 2

        rb = c.post(f"/api/prompts/{tid}/rollback", headers=h, json={"version_number": 1})
        assert rb.status_code == 200
        assert rb.json()["active_version"] == 1

        rend = c.post(f"/api/prompts/{tid}/render", headers=h, json={"variables": {"query": "SELECT 1"}})
        assert rend.status_code == 200
        assert rend.json()["rendered_prompt"] == "Explain SELECT 1"
