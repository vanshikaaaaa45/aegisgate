"""Run 2 integration tests: two stub providers on different ports, shared Redis CB, durable lifecycle & sweeper."""

from __future__ import annotations

import os
import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

if os.getenv("AEGIS_INTEGRATION") != "1":
    pytest.skip("set AEGIS_INTEGRATION=1 to run", allow_module_level=True)

import redis
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app import main as m
from app.circuit_breaker import SharedCircuitBreaker
from app.config import Settings
from app.db import ensure_schema, get_db_conn
from app.providers import ProviderRouter
from app.tenants_repo import TenantRepository


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_stub(app: FastAPI) -> str:
    port = _free_port()
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    for _ in range(50):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                return f"http://127.0.0.1:{port}/v1"
        except OSError:
            time.sleep(0.05)
    raise RuntimeError("Stub server failed to start")


@pytest.fixture(scope="module")
def two_stubs():
    calls_1: list[dict] = []
    calls_2: list[dict] = []

    app1 = FastAPI()
    @app1.post("/v1/chat/completions")
    async def _c1(req: Request):
        calls_1.append(await req.json())
        return JSONResponse({"error": "primary down"}, status_code=503)

    app2 = FastAPI()
    @app2.post("/v1/chat/completions")
    async def _c2(req: Request):
        calls_2.append(await req.json())
        return {
            "choices": [{"message": {"content": "from-stub-2"}}],
            "usage": {"prompt_tokens": 6, "completion_tokens": 4},
        }

    return _start_stub(app1), _start_stub(app2), calls_1, calls_2


@pytest.fixture(autouse=True)
def _clean_state():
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


def test_two_stub_providers_fallback_and_attempt_log_and_disabled_skip(two_stubs):
    url1, url2, calls1, calls2 = two_stubs
    calls1.clear()
    calls2.clear()

    with TestClient(m.app) as c:
        reg = c.post(
            "/api/auth/register",
            json={"email": "fb@example.com", "password": "StrongPassword123!", "full_name": "F", "workspace_name": "WS"},
        )
        h = {"Authorization": f"Bearer {reg.json()['access_token']}"}
        # Configure groq -> url1 (fails 503), openai -> url2 (succeeds), ollama -> disabled
        assert c.post("/api/providers/credentials", headers=h, json={"provider": "groq", "api_key": "k1", "base_url": url1, "is_enabled": True}).status_code == 200
        assert c.post("/api/providers/credentials", headers=h, json={"provider": "openai", "api_key": "k2", "base_url": url2, "is_enabled": True}).status_code == 200
        assert c.post("/api/providers/credentials", headers=h, json={"provider": "ollama", "api_key": "", "base_url": "", "is_enabled": False}).status_code == 200

        app = c.post(
            "/api/tenants",
            headers=h,
            json={
                "name": "fb-app",
                "primary_model": "openai/gpt-oss-120b",
                "fallback_model": "gpt-4o-mini",
                "fallback_chain": ["ollama/llama3.2", "openai/gpt-oss-120b", "gpt-4o-mini"],
                "routing_mode": "quality",
            },
        ).json()
        key = app["raw_api_key"]

        resp = c.post("/v1/chat/completions", headers={"X-API-Key": key}, json={"messages": [{"role": "user", "content": "hello fallback"}]})
        assert resp.status_code == 200
        body = resp.json()
        assert body["choices"][0]["message"]["content"] == "from-stub-2"
        assert body["aegis"]["fallback_triggered"] is True
        assert len(calls1) == 1
        assert len(calls2) == 1

        reqs = c.get("/api/requests/recent", headers=h).json()["requests"]
        attempts = reqs[0]["attempts"]
        assert len(attempts) == 3
        assert attempts[0]["outcome"] == "skipped" and attempts[0]["error_class"] == "provider_disabled"
        assert attempts[1]["outcome"] == "failed" and attempts[1]["provider"] == "groq"
        assert attempts[2]["outcome"] == "success" and attempts[2]["provider"] == "openai"


def test_shared_redis_circuit_breaker_across_routers_and_single_probe():
    rurl = os.environ["REDIS_URL"]
    cb1 = SharedCircuitBreaker(redis_url=rurl, probe_ttl_seconds=10)
    cb2 = SharedCircuitBreaker(redis_url=rurl, probe_ttl_seconds=10)
    key = "ws_shared:groq:openai/gpt-oss-120b"

    # Open in cb1 -> visible as OPEN in cb2
    cb1.record_failure(key, threshold=2, recovery_seconds=1)
    cb1.record_failure(key, threshold=2, recovery_seconds=1)
    allowed2, state2 = cb2.allow_request(key)
    assert allowed2 is False and state2 == "OPEN"

    # Wait for recovery window -> concurrent half-open attempts allow EXACTLY ONE probe
    time.sleep(1.15)
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda i: (cb1 if i % 2 == 0 else cb2).allow_request(key), range(8)))
    probes = [r for r in results if r == (True, "HALF_OPEN_PROBE")]
    assert len(probes) == 1


def test_durable_lifecycle_crash_sweeper_idempotent_and_concurrent_budget():
    repo = TenantRepository()
    u = repo.create_user_and_workspace(email="swp@example.com", full_name="S", password_hash="h", workspace_name="WS-S")
    t = repo.create_tenant(workspace_id=str(u["workspace"]["id"]), created_by=str(u["user"]["id"]), name="swp-app", daily_budget_usd=1.00)["tenant"]
    tid = str(t["id"])

    # Simulate crash after submit: reserve $0.25, create request, mark submitted, backdate updated_at
    res_id = repo.reserve_daily_budget(tid, 0.25)
    assert res_id is not None
    req_id = "req_crash_sim_1"
    repo.create_gateway_request(
        request_id=req_id,
        tenant_id=tid,
        model_requested="openai/gpt-oss-120b",
        guardrail_status="clean",
        prompt_preview="crash",
        routing_reason="policy:quality",
        estimated_cost_usd=0.25,
        pricing_version="2026-12-v1",
        price_known=True,
        reservation_id=res_id,
    )
    assert repo.mark_request_submitted(req_id) is True

    with get_db_conn() as c:
        with c.cursor() as cur:
            cur.execute("UPDATE gateway_requests SET updated_at = NOW() - INTERVAL '10 minutes' WHERE request_id = %s", (req_id,))
        c.commit()

    # Run sweeper once
    assert repo.reconcile_stuck_requests(stale_seconds=60) == 1
    # Run sweeper twice -> idempotent (0 changes)
    assert repo.reconcile_stuck_requests(stale_seconds=60) == 0

    # Verify spend is $0.25 (not $0.50!) and reservation is reconciled
    assert pytest.approx(repo.get_daily_spend(tid), abs=1e-6) == 0.25
    with get_db_conn() as c:
        with c.cursor() as cur:
            cur.execute("SELECT lifecycle_state, status, cost_usd, cost_source FROM gateway_requests WHERE request_id = %s", (req_id,))
            row = cur.fetchone()
            assert row["lifecycle_state"] == "reconciled"
            assert row["status"] == "unknown"
            assert row["cost_source"] == "estimated"
            assert pytest.approx(float(row["cost_usd"]), abs=1e-6) == 0.25
            cur.execute("SELECT status FROM budget_reservations WHERE id = %s", (res_id,))
            assert cur.fetchone()["status"] == "reconciled"

    # Remaining budget is $0.75; 20 concurrent $0.10 reservations can succeed at most 7 times
    with ThreadPoolExecutor(max_workers=20) as pool:
        res_ids = list(pool.map(lambda _: repo.reserve_daily_budget(tid, 0.10), range(20)))
    assert len([x for x in res_ids if x is not None]) == 7
