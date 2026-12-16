"""Milestone 8 live PostgreSQL + Redis integration tests for Enterprise Governance & Audit Export."""

from __future__ import annotations

import csv
import io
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
                "TRUNCATE eval_runs, eval_datasets, prompt_template_versions, prompt_templates, "
                "gateway_attempts, budget_reservations, gateway_requests, "
                "guardrail_events, finops_recommendations, admin_audit_logs, "
                "workspace_provider_configs, api_keys, tenants, "
                "workspace_memberships, workspaces, users, revoked_tokens CASCADE"
            )
        c.commit()
    m._repo = m._cache = m._rate_limiter = m._router = m._finops = None


def test_milestone8_enterprise_governance_and_audit_export_live_postgres():
    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "m8_live@example.com", "password": "StrongPassword123!", "full_name": "M8", "workspace_name": "WS-M8"},
        )
        assert reg.status_code == 201
        h = {"Authorization": f"Bearer {reg.json()['access_token']}"}

        applied = c.post("/api/governance/apply-template", headers=h, json={"template_id": "strict_enterprise"})
        assert applied.status_code == 200
        assert applied.json()["retention"]["retention_enabled"] is True
        assert applied.json()["retention"]["retention_days"] == 30

        overview = c.get("/api/governance/overview", headers=h)
        assert overview.status_code == 200
        assert overview.json()["workspace"]["name"] == "WS-M8"
        assert overview.json()["retention"]["retention_days"] == 30

        csv_resp = c.get("/api/audit-logs/export?format=csv", headers=h)
        assert csv_resp.status_code == 200
        rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
        assert any(r["action"] == "governance.template_applied" for r in rows)

        json_resp = c.get("/api/audit-logs/export?format=json", headers=h)
        assert json_resp.status_code == 200
        assert any(log["action"] == "governance.template_applied" for log in json_resp.json()["logs"])
