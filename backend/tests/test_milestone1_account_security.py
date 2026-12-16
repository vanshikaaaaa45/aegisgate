"""Milestone 1 Account Security unit tests: email verification, password reset, TOTP MFA, recovery codes, sessions."""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import main as main_module
from app.auth import totp_code
from app.providers import ProviderRouter
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo


def _setup(monkeypatch):
    repo = InMemoryTenantRepo()
    cache = SemanticCache(redis_url="redis://127.0.0.1:59999")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999")

    async def _ok(provider, model, messages, temp, max_tok):
        return {"content": "ok", "prompt_tokens": 10, "completion_tokens": 5, "provider": provider}

    router = ProviderRouter(transport_fn=_ok)
    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    return TestClient(main_module.app), repo


def test_email_verification_and_optional_enforcement(monkeypatch):
    client, _ = _setup(monkeypatch)
    reg = client.post(
        "/api/auth/register",
        json={"email": "verif@aegis.test", "password": "StrongPassword123!", "full_name": "V", "workspace_name": "WS-V"},
    )
    assert reg.status_code == 201
    tok = reg.json()["access_token"]
    h = {"Authorization": f"Bearer {tok}"}

    assert client.get("/api/auth/me", headers=h).json()["user"]["email_verified"] is False

    monkeypatch.setattr(main_module.settings, "require_email_verification", True)
    blocked = client.post("/api/auth/login", json={"email": "verif@aegis.test", "password": "StrongPassword123!"})
    assert blocked.status_code == 403

    req = client.post("/api/auth/verify-email/request", headers=h, json={})
    assert req.status_code == 200
    dev_tok = req.json()["dev_token"]

    conf = client.post("/api/auth/verify-email/confirm", json={"token": dev_tok})
    assert conf.status_code == 200
    assert conf.json()["user"]["email_verified"] is True
    # Single-use token cannot be replayed
    assert client.post("/api/auth/verify-email/confirm", json={"token": dev_tok}).status_code == 400

    ok_login = client.post("/api/auth/login", json={"email": "verif@aegis.test", "password": "StrongPassword123!"})
    assert ok_login.status_code == 200


def test_forgot_and_reset_password_revokes_active_sessions(monkeypatch):
    client, _ = _setup(monkeypatch)
    reg = client.post(
        "/api/auth/register",
        json={"email": "reset@aegis.test", "password": "OldPassword123!", "full_name": "R", "workspace_name": "WS-R"},
    )
    old_tok = reg.json()["access_token"]
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {old_tok}"}).status_code == 200

    # Unknown email still returns 200 (anti-enumeration)
    assert client.post("/api/auth/forgot-password", json={"email": "nobody@aegis.test"}).status_code == 200

    fp = client.post("/api/auth/forgot-password", json={"email": "reset@aegis.test"})
    assert fp.status_code == 200
    reset_tok = fp.json()["dev_token"]

    rp = client.post("/api/auth/reset-password", json={"token": reset_tok, "new_password": "NewStrongPassword456!"})
    assert rp.status_code == 200
    # Token is single-use
    assert client.post("/api/auth/reset-password", json={"token": reset_tok, "new_password": "AnotherPassword789!"}).status_code == 400

    # Prior session token was revoked on password reset
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {old_tok}"}).status_code == 401
    # Old password fails, new password succeeds
    assert client.post("/api/auth/login", json={"email": "reset@aegis.test", "password": "OldPassword123!"}).status_code == 401
    assert client.post("/api/auth/login", json={"email": "reset@aegis.test", "password": "NewStrongPassword456!"}).status_code == 200


def test_totp_mfa_login_challenge_recovery_codes_and_disable(monkeypatch):
    client, _ = _setup(monkeypatch)
    reg = client.post(
        "/api/auth/register",
        json={"email": "mfa@aegis.test", "password": "StrongPassword123!", "full_name": "M", "workspace_name": "WS-M"},
    )
    h = {"Authorization": f"Bearer {reg.json()['access_token']}"}

    setup = client.post("/api/auth/mfa/setup", headers=h)
    assert setup.status_code == 200
    secret = setup.json()["secret"]
    assert "otpauth://totp/" in setup.json()["otpauth_uri"]

    en = client.post("/api/auth/mfa/enable", headers=h, json={"code": totp_code(secret)})
    assert en.status_code == 200
    assert en.json()["mfa_enabled"] is True
    rec_codes = en.json()["recovery_codes"]
    assert len(rec_codes) == 8

    # Login now returns MFA challenge instead of access token
    login = client.post("/api/auth/login", json={"email": "mfa@aegis.test", "password": "StrongPassword123!"})
    assert login.status_code == 200
    assert login.json()["mfa_required"] is True
    mfa_tok = login.json()["mfa_token"]

    # Challenge token cannot be used as Bearer access token
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {mfa_tok}"}).status_code == 401

    # Verify with TOTP
    v1 = client.post("/api/auth/mfa/verify", json={"mfa_token": mfa_tok, "code": totp_code(secret)})
    assert v1.status_code == 200
    assert v1.json()["access_token"]

    # Verify with single-use recovery code
    login2 = client.post("/api/auth/login", json={"email": "mfa@aegis.test", "password": "StrongPassword123!"})
    mfa_tok2 = login2.json()["mfa_token"]
    v2 = client.post("/api/auth/mfa/verify", json={"mfa_token": mfa_tok2, "code": rec_codes[0]})
    assert v2.status_code == 200
    # Reusing same recovery code fails
    assert client.post("/api/auth/mfa/verify", json={"mfa_token": mfa_tok2, "code": rec_codes[0]}).status_code == 401

    # Regenerate recovery codes & disable MFA
    regen = client.post("/api/auth/mfa/recovery-codes/regenerate", headers=h, json={"code": totp_code(secret)})
    assert regen.status_code == 200
    assert len(regen.json()["recovery_codes"]) == 8

    dis = client.post("/api/auth/mfa/disable", headers=h, json={"password": "StrongPassword123!", "code": totp_code(secret)})
    assert dis.status_code == 200
    assert dis.json()["mfa_enabled"] is False


def test_session_management_and_api_key_compatibility(monkeypatch):
    client, _ = _setup(monkeypatch)
    reg = client.post(
        "/api/auth/register",
        json={"email": "sess@aegis.test", "password": "StrongPassword123!", "full_name": "S", "workspace_name": "WS-S"},
    )
    tok1 = reg.json()["access_token"]
    login2 = client.post("/api/auth/login", json={"email": "sess@aegis.test", "password": "StrongPassword123!"})
    tok2 = login2.json()["access_token"]
    h2 = {"Authorization": f"Bearer {tok2}"}

    sess = client.get("/api/auth/sessions", headers=h2).json()["sessions"]
    assert len(sess) == 2
    other = next(s for s in sess if not s["is_current"])

    assert client.delete(f"/api/auth/sessions/{other['id']}", headers=h2).status_code == 200
    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {tok1}"}).status_code == 401
    assert client.get("/api/auth/me", headers=h2).status_code == 200

    # API key auth remains unaffected
    raw_key = client.post("/api/tenants", headers=h2, json={"name": "sess-app"}).json()["raw_api_key"]
    assert client.post("/v1/chat/completions", headers={"X-API-Key": raw_key}, json={"messages": [{"role": "user", "content": "hi"}]}).status_code == 200


def test_email_verification_cookie_auth_rate_limit_and_security(monkeypatch):
    client, repo = _setup(monkeypatch)

    # Unauthorized request rejected
    assert client.post("/api/auth/verify-email/request", json={}).status_code == 401

    # Register sets HttpOnly cookie; test cookie-based request without Authorization header
    reg = client.post(
        "/api/auth/register",
        json={"email": "cookie_verif@aegis.test", "password": "StrongPassword123!", "full_name": "CV", "workspace_name": "WS-CV"},
    )
    assert reg.status_code == 201

    # Cross-account attempt rejected
    cross = client.post("/api/auth/verify-email/request", headers={"Origin": "http://localhost:5174"}, json={"email": "victim@aegis.test"})
    assert cross.status_code == 403

    # Empty/missing token on confirm rejected
    assert client.post("/api/auth/verify-email/confirm", json={"token": "   "}).status_code in (400, 422)
    assert client.post("/api/auth/verify-email/confirm", json={}).status_code == 422

    # Production mode never exposes dev_token and returns 503 if SMTP not configured
    monkeypatch.setattr(main_module.settings, "app_env", "production")
    prod_req = client.post("/api/auth/verify-email/request", headers={"Authorization": f"Bearer {reg.json()['access_token']}"}, json={})
    assert prod_req.status_code == 503
    assert "dev_token" not in prod_req.json()
    monkeypatch.setattr(main_module.settings, "app_env", "development")

    # Cookie-only request succeeds in dev mode (with valid browser Origin)
    ok_req = client.post("/api/auth/verify-email/request", headers={"Origin": "http://localhost:5174"}, json={})
    assert ok_req.status_code == 200
    tok = ok_req.json()["dev_token"]

    # Expired token rejected
    for rec in repo.email_verification_tokens.values():
        rec["expires_at"] = 1.0
    assert client.post("/api/auth/verify-email/confirm", json={"token": tok}).status_code == 400

    # Re-issue, verify, and ensure single-use cannot be replayed
    ok_req2 = client.post("/api/auth/verify-email/request", headers={"Origin": "http://localhost:5174"}, json={})
    assert ok_req2.status_code == 200
    tok2 = ok_req2.json()["dev_token"]
    assert client.post("/api/auth/verify-email/confirm", json={"token": tok2}).status_code == 200
    assert client.post("/api/auth/verify-email/confirm", json={"token": tok2}).status_code == 400

    # Rate limiting enforced on repeated requests
    unverified = client.post(
        "/api/auth/register",
        json={"email": "ratelim@aegis.test", "password": "StrongPassword123!", "full_name": "RL", "workspace_name": "WS-RL"},
    )
    assert unverified.status_code == 201
    statuses = [client.post("/api/auth/verify-email/request", headers={"Origin": "http://localhost:5174"}, json={}).status_code for _ in range(7)]
    assert 429 in statuses


def test_mfa_setup_blocked_when_already_enabled(monkeypatch):
    from app.auth import totp_code

    client, _ = _setup(monkeypatch)
    reg = client.post(
        "/api/auth/register",
        json={"email": "mfa_guard@aegis.test", "password": "StrongPassword123!", "full_name": "MG", "workspace_name": "WS-MG"},
    )
    h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
    secret = client.post("/api/auth/mfa/setup", headers=h).json()["secret"]
    assert client.post("/api/auth/mfa/enable", headers=h, json={"code": totp_code(secret)}).status_code == 200
    re_setup = client.post("/api/auth/mfa/setup", headers=h)
    assert re_setup.status_code == 400


def test_smtp_email_delivery_and_prod_guard(monkeypatch):
    client, _ = _setup(monkeypatch)
    reg = client.post(
        "/api/auth/register",
        json={"email": "smtp_user@aegis.test", "password": "StrongPassword123!", "full_name": "SM", "workspace_name": "WS-SM"},
    )
    assert reg.status_code == 201
    h = {"Authorization": f"Bearer {reg.json()['access_token']}"}

    # Production without SMTP_HOST fails closed (503) on both verify-email and forgot-password
    monkeypatch.setattr(main_module.settings, "app_env", "production")
    monkeypatch.setattr(main_module.settings, "smtp_host", "")
    assert client.post("/api/auth/verify-email/request", headers=h, json={}).status_code == 503
    assert client.post("/api/auth/forgot-password", json={"email": "smtp_user@aegis.test"}).status_code == 503

    # Production with SMTP_HOST sends email via SMTP and never leaks dev_token
    sent: list[dict] = []

    def _fake_send(cfg, *, to_email, subject, body_text):
        sent.append({"to": to_email, "subject": subject, "body": body_text})

    monkeypatch.setattr(main_module.settings, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(main_module, "send_email_sync", _fake_send)

    vr = client.post("/api/auth/verify-email/request", headers=h, json={})
    assert vr.status_code == 200
    assert "dev_token" not in vr.json()

    fp = client.post("/api/auth/forgot-password", json={"email": "smtp_user@aegis.test"})
    assert fp.status_code == 200
    assert "dev_token" not in fp.json()
    assert len(sent) == 2
    assert sent[0]["to"] == "smtp_user@aegis.test"
    assert sent[1]["to"] == "smtp_user@aegis.test"


def test_smtp_plaintext_rejected_in_production(monkeypatch):
    import pytest as _pytest
    from app.config import Settings
    from app.email_sender import send_email_sync

    cfg = Settings(
        app_env="production",
        jwt_secret="x" * 32,
        credential_encryption_key="y" * 32,
        metrics_token="z" * 16,
        database_url="postgresql://aegis:strong_pg_pass@localhost:5434/aegisgate",
        redis_url="redis://:strong_redis_pass@localhost:6381/0",
        smtp_host="smtp.example.com",
        smtp_use_tls="none",
    )
    with _pytest.raises(RuntimeError, match="SMTP_USE_TLS"):
        cfg.validate_security_config()
    with _pytest.raises(RuntimeError, match="Plaintext SMTP"):
        send_email_sync(cfg, to_email="a@example.com", subject="s", body_text="b")


def test_dns_pinning_fails_closed_when_backend_unavailable(monkeypatch):
    import httpx
    import pytest as _pytest
    from app import url_guard

    monkeypatch.setattr(url_guard, "validate_provider_base_url", lambda url, allow_private=False: ["93.184.216.34"])

    class _NoPoolTransport:
        pass

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", _NoPoolTransport)
    with _pytest.raises(ValueError, match="DNS pinning backend unavailable"):
        url_guard.build_safe_async_client("https://api.example.com/v1", allow_private=False)


def test_ready_returns_503_when_migrations_pending(monkeypatch):
    from app import db as db_mod
    from unittest.mock import MagicMock

    client, _ = _setup(monkeypatch)
    fake_conn = MagicMock()
    fake_conn.__enter__.return_value = fake_conn
    fake_conn.__exit__.return_value = False
    monkeypatch.setattr(db_mod, "get_db_conn", lambda: fake_conn)
    monkeypatch.setattr(db_mod, "check_migrations_applied", lambda: (False, "pending migrations: 1"))
    monkeypatch.setattr(main_module, "check_redis_health", lambda: (True, "connected"))
    r = client.get("/ready")
    assert r.status_code == 503
    assert r.json()["database"] == "unavailable"
