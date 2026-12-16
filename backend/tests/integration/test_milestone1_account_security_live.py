"""Milestone 1 live PostgreSQL + Redis integration tests for Account Security."""

from __future__ import annotations

import os

import pytest

if os.getenv("AEGIS_INTEGRATION") != "1":
    pytest.skip("set AEGIS_INTEGRATION=1 to run", allow_module_level=True)

import redis
from fastapi.testclient import TestClient

from app import main as m
from app.auth import totp_code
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
                "workspace_memberships, workspaces, email_verification_tokens, "
                "password_reset_tokens, mfa_recovery_codes, user_sessions, users, revoked_tokens CASCADE"
            )
        c.commit()
    m._repo = m._cache = m._rate_limiter = m._router = m._finops = None


def test_account_security_end_to_end_live_postgres_redis():
    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "m1_live@example.com", "password": "StrongPassword123!", "full_name": "M1", "workspace_name": "WS-M1"},
        )
        assert reg.status_code == 201
        tok1 = reg.json()["access_token"]
        h1 = {"Authorization": f"Bearer {tok1}"}

        # 1. Email verification
        ver_req = c.post("/api/auth/verify-email/request", headers=h1, json={})
        assert ver_req.status_code == 200
        assert c.post("/api/auth/verify-email/confirm", json={"token": ver_req.json()["dev_token"]}).status_code == 200
        assert c.get("/api/auth/me", headers=h1).json()["user"]["email_verified"] is True

        # 2. TOTP MFA setup + enable + login challenge + recovery code
        setup = c.post("/api/auth/mfa/setup", headers=h1).json()
        en = c.post("/api/auth/mfa/enable", headers=h1, json={"code": totp_code(setup["secret"])})
        assert en.status_code == 200
        recovery_codes = en.json()["recovery_codes"]

        login = c.post("/api/auth/login", json={"email": "m1_live@example.com", "password": "StrongPassword123!"}).json()
        assert login["mfa_required"] is True
        v = c.post("/api/auth/mfa/verify", json={"mfa_token": login["mfa_token"], "code": recovery_codes[0]}).json()
        tok2 = v["access_token"]
        h2 = {"Authorization": f"Bearer {tok2}"}

        # 3. Session management: revoke other sessions
        assert len(c.get("/api/auth/sessions", headers=h2).json()["sessions"]) == 2
        rev_others = c.post("/api/auth/sessions/revoke-others", headers=h2)
        assert rev_others.status_code == 200
        assert rev_others.json()["revoked_count"] == 1
        assert c.get("/api/auth/me", headers=h1).status_code == 401
        assert c.get("/api/auth/me", headers=h2).status_code == 200

        # 4. Forgot + reset password revokes remaining active session
        fp = c.post("/api/auth/forgot-password", json={"email": "m1_live@example.com"}).json()
        assert c.post("/api/auth/reset-password", json={"token": fp["dev_token"], "new_password": "EvenStrongerPassword789!"}).status_code == 200
        assert c.get("/api/auth/me", headers=h2).status_code == 401
