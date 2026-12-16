"""FinOps v1 live PostgreSQL + Redis integration tests: overview, revert, concurrent approvals & reservations."""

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


def test_finops_v1_overview_approve_revert_and_concurrent_approvals():
    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "fin1@example.com", "password": "StrongPassword123!", "full_name": "F1", "workspace_name": "WS-F1"},
        )
        h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
        app = c.post("/api/tenants", headers=h, json={"name": "finops-live-app", "daily_budget_usd": 12.0}).json()["tenant"]
        tid = app["id"]

        ov = c.get("/api/finops/summary?window_days=30", headers=h)
        assert ov.status_code == 200
        assert ov.json()["total_daily_budget_usd"] == 12.0

        rec = c.post("/api/finops/analyze", headers=h, json={"tenant_id": tid})
        assert rec.status_code == 200
        rec_id = rec.json()["id"]

        # Concurrent approvals: exactly 1 succeeds (200), remaining 7 get 409
        def _approve(_):
            return c.post(f"/api/finops/recommendations/{rec_id}/approve", headers=h, json={"decision": "approved"}).status_code

        with ThreadPoolExecutor(max_workers=8) as pool:
            codes = list(pool.map(_approve, range(8)))
        assert codes.count(200) == 1
        assert codes.count(409) == 7

        # Revert restores original policy and records status='reverted' in PostgreSQL
        rev = c.post(f"/api/finops/recommendations/{rec_id}/revert", headers=h, json={"comment": "live revert"})
        assert rev.status_code == 200
        assert rev.json()["status"] == "reverted"
        assert rev.json()["reverted_by_email"] == "fin1@example.com"


def test_finops_v1_concurrent_budget_reservations_never_exceed_budget():
    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "conc_fin@example.com", "password": "StrongPassword123!", "full_name": "CF", "workspace_name": "WS-CF"},
        )
        h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
        tid = c.post("/api/tenants", headers=h, json={"name": "conc-fin-app", "daily_budget_usd": 0.05}).json()["tenant"]["id"]

    repo = TenantRepository(get_db_conn)

    def _reserve(_):
        return repo.reserve_daily_budget(tid, 0.02)

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(_reserve, range(20)))

    allowed = [r for r in results if r is not None]
    assert len(allowed) == 2  # 2 * $0.02 = $0.04 <= $0.05; 3rd would be $0.06 > $0.05
