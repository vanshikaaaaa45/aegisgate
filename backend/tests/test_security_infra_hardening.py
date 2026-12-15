"""Tests for production config, connect-time SSRF/DNS-rebinding, throttling/proxies, CSRF, and MCP scope."""

from __future__ import annotations

import asyncio
import json
import socket
import uuid
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

from app import main as main_module
from app.config import Settings
from app.mcp_server import AegisMCPClient, build_aegis_mcp_server
from app.providers import NonRetryableProviderError, ProviderRouter
from app.rate_limiter import SlidingWindowRateLimiter
from app.url_guard import build_safe_async_client, validate_provider_base_url
from tests.test_phase1_gateway import InMemoryTenantRepo


def _setup(monkeypatch, *, trusted_proxies: str = ""):
    repo = InMemoryTenantRepo()
    limiter = SlidingWindowRateLimiter(redis_url="", fail_open=True)
    router = ProviderRouter()
    monkeypatch.setattr(main_module, "_repo", repo)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    monkeypatch.setattr(main_module, "_router", router)
    monkeypatch.setattr(main_module.settings, "trusted_proxies", trusted_proxies)
    return TestClient(main_module.app), repo, router


# ── 1 & 2. Production config validation ───────────────────────────────────────


def test_prod_config_rejects_missing_or_weak_redis_and_metrics_and_pg():
    base = dict(
        app_env="production",
        jwt_secret="j" * 32,
        credential_encryption_key="c" * 32,
        metrics_token="m" * 20,
        database_url="postgresql://aegis:strong_pg_pass_123@postgres:5432/aegisgate",
        redis_url="redis://:strong_redis_pass_123@redis:6379/0",
    )
    Settings(**base).validate_security_config()

    with pytest.raises(RuntimeError, match="METRICS_TOKEN"):
        Settings(**{**base, "metrics_token": ""}).validate_security_config()

    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        Settings(**{**base, "database_url": "postgresql://aegis:aegis_dev_pass@postgres:5432/aegisgate"}).validate_security_config()

    with pytest.raises(RuntimeError, match="REDIS_URL"):
        Settings(**{**base, "redis_url": "redis://redis:6379/0"}).validate_security_config()

    with pytest.raises(RuntimeError, match="REDIS_URL"):
        Settings(**{**base, "redis_url": "redis://:changeme@redis:6379/0"}).validate_security_config()


# ── 4. Provider URL security at connect time ──────────────────────────────────


@pytest.mark.parametrize(
    "bad_ip",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.5",
        "192.168.1.10",
        "169.254.169.254",
        "::1",
        "::",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",
        "::ffff:169.254.169.254",
    ],
)
def test_url_guard_blocks_private_ipv6_and_metadata_addresses(bad_ip: str):
    fake_info = [(socket.AF_INET6 if ":" in bad_ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (bad_ip, 443))]
    with patch("app.url_guard.socket.getaddrinfo", return_value=fake_info):
        with pytest.raises(ValueError, match="private or local"):
            validate_provider_base_url("https://rebind.example.com/v1", allow_private=False)


def test_url_guard_rejects_embedded_credentials_even_when_private_allowed():
    with pytest.raises(ValueError, match="credentials"):
        validate_provider_base_url("https://user:secret@example.com/v1", allow_private=True)


def test_url_guard_pins_first_public_dns_and_rejects_rebinding_to_private():
    public_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
    private_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]

    with patch("app.url_guard.socket.getaddrinfo", side_effect=[public_info, private_info]):
        client = build_safe_async_client("https://api.example.com/v1", allow_private=False)
        assert client.follow_redirects is False
        backend = client._transport._pool._network_backend
        assert getattr(backend, "_pinned_ip", None) == "93.184.216.34"
        asyncio.run(client.aclose())

        # Second connect-time validation after DNS flips to private IP must fail
        with pytest.raises(ValueError, match="private or local"):
            build_safe_async_client("https://api.example.com/v1", allow_private=False)


def test_provider_call_rejects_redirect_response(monkeypatch):
    router = ProviderRouter(settings=Settings(app_env="production", allow_private_provider_urls=False))

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, *args, **kwargs):
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})

    monkeypatch.setattr("app.providers.build_safe_async_client", lambda *a, **kw: _FakeClient())

    with pytest.raises(NonRetryableProviderError, match="redirects disabled"):
        asyncio.run(
            router._call_upstream(
                provider="openai",
                model="gpt-4o-mini",
                messages=[{"role": "user", "content": "hi"}],
                temperature=0.0,
                max_tokens=16,
                provider_overrides={"openai": {"api_key": "sk-test", "base_url": "https://api.example.com/v1"}},
            )
        )


# ── 5. Login throttling and trusted proxies ───────────────────────────────────


def test_trusted_proxy_gives_separate_ip_buckets_and_account_limit(monkeypatch):
    # TestClient sets client.host == "testclient"; use a custom Request.client via trusted CIDR
    client, _, _ = _setup(monkeypatch, trusted_proxies="0.0.0.0/0,::/0")
    # Also allow "testclient" by mocking _is_trusted_proxy for this unit test
    monkeypatch.setattr(main_module, "_is_trusted_proxy", lambda ip: ip in ("testclient", "10.0.0.1"))

    # Exhaust IP bucket for 203.0.113.10 using distinct emails
    for i in range(15):
        r = client.post(
            "/api/auth/login",
            headers={"X-Forwarded-For": "203.0.113.10"},
            json={"email": f"u{i}@example.com", "password": "wrong"},
        )
        assert r.status_code == 401
    r_blocked = client.post(
        "/api/auth/login",
        headers={"X-Forwarded-For": "203.0.113.10"},
        json={"email": "u99@example.com", "password": "wrong"},
    )
    assert r_blocked.status_code == 429

    # Different client behind the same proxy still has its own IP bucket
    r_other = client.post(
        "/api/auth/login",
        headers={"X-Forwarded-For": "203.0.113.11"},
        json={"email": "other@example.com", "password": "wrong"},
    )
    assert r_other.status_code == 401

    # Account-based throttling: same email across 15 different IPs gets throttled on 16th
    for i in range(15):
        r = client.post(
            "/api/auth/login",
            headers={"X-Forwarded-For": f"198.51.100.{i + 1}"},
            json={"email": "victim@example.com", "password": "wrong"},
        )
        assert r.status_code == 401
    r_acct_blocked = client.post(
        "/api/auth/login",
        headers={"X-Forwarded-For": "198.51.100.250"},
        json={"email": "victim@example.com", "password": "wrong"},
    )
    assert r_acct_blocked.status_code == 429


def test_spoofed_xff_from_untrusted_client_is_ignored(monkeypatch):
    client, _, _ = _setup(monkeypatch, trusted_proxies="")
    for i in range(15):
        r = client.post(
            "/api/auth/login",
            headers={"X-Forwarded-For": f"203.0.113.{i + 1}"},
            json={"email": f"user{i}@example.com", "password": "wrong"},
        )
        assert r.status_code == 401
    # 16th request with a new spoofed X-Forwarded-For still shares the peer IP bucket -> 429
    r_blocked = client.post(
        "/api/auth/login",
        headers={"X-Forwarded-For": "203.0.113.200"},
        json={"email": "user200@example.com", "password": "wrong"},
    )
    assert r_blocked.status_code == 429


# ── 6. CSRF for cookie flows ──────────────────────────────────────────────────


def test_csrf_cookie_flows_require_configured_origin_bearer_unaffected(monkeypatch):
    client, _, _ = _setup(monkeypatch)
    reg = client.post(
        "/api/auth/register",
        json={"email": "csrf@example.com", "password": "StrongPassword123!", "full_name": "C", "workspace_name": "W"},
    )
    assert reg.status_code == 201
    token = reg.json()["access_token"]

    # Foreign origin with cookie-only auth -> 403
    r_foreign = client.post("/api/auth/logout", headers={"Origin": "https://evil.example.com"})
    assert r_foreign.status_code == 403

    # Missing Origin/Referer with cookie-only auth -> 403
    r_missing = client.post("/api/auth/logout")
    assert r_missing.status_code == 403

    # Bearer-token endpoint without Origin -> unaffected (201)
    r_bearer = client.post(
        "/api/tenants",
        headers={"Authorization": f"Bearer {token}"},
        json={"name": "bearer-app", "routing_mode": "auto"},
    )
    assert r_bearer.status_code == 201

    # Configured origin with cookie-only auth -> 200
    r_ok = client.post("/api/auth/logout", headers={"Origin": "http://localhost:5174"})
    assert r_ok.status_code == 200


# ── 7. MCP tool scope ─────────────────────────────────────────────────────────


def test_mcp_tools_require_workspace_id_and_verify_tenant_ownership():
    repo = InMemoryTenantRepo()
    router = ProviderRouter()
    u1 = repo.create_user_and_workspace(email="a@example.com", full_name="A", password_hash="h", workspace_name="WS-A")
    u2 = repo.create_user_and_workspace(email="b@example.com", full_name="B", password_hash="h", workspace_name="WS-B")
    ws_a = str(u1["workspace"]["id"])
    ws_b = str(u2["workspace"]["id"])
    t_a = str(repo.create_tenant(workspace_id=ws_a, created_by=str(u1["user"]["id"]), name="app-a")["tenant"]["id"])
    t_b = str(repo.create_tenant(workspace_id=ws_b, created_by=str(u2["user"]["id"]), name="app-b")["tenant"]["id"])

    mcp = AegisMCPClient(build_aegis_mcp_server(repo, router))

    # Empty workspace_id rejected on all 5 tools
    for tool_name in (
        "list_tenants_overview",
        "get_tenant_spend",
        "get_provider_health",
        "get_guardrail_blocks",
        "get_cache_stats",
    ):
        res = asyncio.run(mcp.call_tool(tool_name, {"workspace_id": ""}))
        assert "error" in res

    # Cross-workspace tenant_id rejected
    for tool_name in ("get_tenant_spend", "get_guardrail_blocks", "get_cache_stats"):
        res = asyncio.run(mcp.call_tool(tool_name, {"workspace_id": ws_a, "tenant_id": t_b}))
        assert "error" in res

    # Valid workspace_id + own tenant_id succeeds and stays scoped
    overview = asyncio.run(mcp.call_tool("list_tenants_overview", {"workspace_id": ws_a}))
    assert overview["count"] == 1
    assert overview["tenants"][0]["id"] == t_a

    spend = asyncio.run(mcp.call_tool("get_tenant_spend", {"workspace_id": ws_a, "tenant_id": t_a}))
    assert "error" not in spend
