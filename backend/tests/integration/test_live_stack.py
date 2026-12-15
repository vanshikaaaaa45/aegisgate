"""Integration tests: real PostgreSQL + real Redis + a LOCAL STUB LLM provider.

Nothing here proves that Groq/OpenAI work; it proves AegisGate's own code paths,
including real HTTP calls to an OpenAI-compatible server.

Run against a THROWAWAY database (data is written and Redis db is flushed):
    AEGIS_INTEGRATION=1 DATABASE_URL=postgresql://... REDIS_URL=redis://localhost:6381/15 \
        pytest tests/integration -v
"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest

if os.getenv("AEGIS_INTEGRATION") != "1":
    pytest.skip("set AEGIS_INTEGRATION=1 to run", allow_module_level=True)

import redis
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from app import main as m
from app.db import ensure_schema

STUB_KEY = "stub-workspace-key-123456"
CALLS: list[dict] = []
stub = FastAPI()


@stub.get("/v1/models")
async def _models(request: Request):
    if request.headers.get("authorization") != f"Bearer {STUB_KEY}":
        return JSONResponse({}, status_code=401)
    return {"data": [{"id": "openai/gpt-oss-20b"}]}


@stub.post("/v1/chat/completions")
async def _chat(request: Request):
    body = await request.json()
    CALLS.append(body)
    prompt = body["messages"][-1]["content"]
    if "FAIL" in prompt:
        return JSONResponse({"error": "boom"}, status_code=500)
    if body.get("stream"):
        async def gen():
            for word in ("one ", "two ", "three"):
                yield f"data: {json.dumps({'choices': [{'delta': {'content': word}}]})}\n\n"
            if "TRUNCATE" not in prompt:
                yield "data: [DONE]\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")
    return {
        "choices": [{"message": {"content": f"answer to: {prompt}"}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }


@pytest.fixture(scope="module")
def stub_url():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(stub, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    yield f"http://127.0.0.1:{port}/v1"
    server.should_exit = True


@pytest.fixture()
def client():
    redis.from_url(m.settings.redis_url).flushdb()
    ensure_schema()
    with TestClient(m.app) as c:
        yield c


def _register(c):
    r = c.post("/api/auth/register", json={"email": f"{uuid.uuid4().hex[:10]}@test.dev", "password": "password123"})
    assert r.status_code == 201, r.text
    c.cookies.clear()
    return {"Authorization": f"Bearer {r.json()['access_token']}"}, r.json()


def _app(c, h, **kw):
    r = c.post("/api/tenants", headers=h, json={"name": f"app-{uuid.uuid4().hex[:8]}", **kw})
    assert r.status_code == 201, r.text
    return r.json()["tenant"]


def _key(c, h, tid, **kw):
    r = c.post("/api/keys", headers=h, json={"tenant_id": tid, "name": "k1", **kw})
    assert r.status_code == 201, r.text
    return r.json()


def _provider(c, h, url):
    r = c.post("/api/providers/credentials", headers=h, json={"provider": "groq", "api_key": STUB_KEY, "base_url": url})
    assert r.status_code == 200 and STUB_KEY not in r.text, r.text


def _chat(c, key, text, **kw):
    return c.post(
        "/v1/chat/completions",
        headers={"X-API-Key": key},
        json={"messages": [{"role": "user", "content": text}], **kw},
    )


def _requests(c, h, tid):
    return c.get(f"/api/requests/recent?tenant_id={tid}", headers=h).json()["requests"]


def test_full_workflow(client, stub_url):
    c = client
    h, _ = _register(c)
    app = _app(c, h, routing_mode="quality")
    created = _key(c, h, app["id"])
    key, key_id = created["raw_api_key"], created["api_key"]["id"]
    _provider(c, h, stub_url)
    assert c.post("/api/providers/groq/test", headers=h).json()["auth_valid"] is True

    before = len(CALLS)
    first = _chat(c, key, "What is a pod?").json()
    assert first["aegis"]["provider"] == "groq" and first["aegis"]["cache_hit"] is False
    assert first["usage"]["total_tokens"] == 18 and first["aegis"]["cost_usd"] > 0
    second = _chat(c, key, "What is a pod?").json()
    assert second["aegis"]["cache_hit"] is True and len(CALLS) == before + 1

    rows = _requests(c, h, app["id"])
    assert len(rows) == 2 and {r["provider"] for r in rows} == {"groq", "semantic-cache"}

    assert c.delete(f"/api/keys/{key_id}", headers=h).status_code == 200
    assert _chat(c, key, "What is a pod?").status_code == 401

    rec = c.post("/api/finops/analyze", headers=h, json={"tenant_id": app["id"]}).json()
    assert rec["status"] == "awaiting_approval"
    ok = c.post(f"/api/finops/recommendations/{rec['id']}/approve", headers=h, json={"decision": "approved"})
    assert ok.status_code == 200, ok.text
    saved = m.get_repo().get_tenant(app["id"])
    assert saved["routing_mode"] == rec["proposed_policy"]["routing_mode"] != "quality"
    actions = [a["action"] for a in c.get("/api/audit-logs", headers=h).json()["logs"]]
    assert actions.count("finops.recommendation_approved") == 1


def test_expired_and_wrong_scope_keys(client):
    h, _ = _register(client)
    app = _app(client, h)
    expired = _key(client, h, app["id"], expires_at="2020-01-01T00:00:00Z")["raw_api_key"]
    scoped = _key(client, h, app["id"], scopes=["analytics:read"])["raw_api_key"]
    assert _chat(client, expired, "hi").status_code == 401
    assert _chat(client, scoped, "hi").status_code == 403


def test_logout_revokes_session(client):
    h, _ = _register(client)
    assert client.post("/api/auth/logout", headers=h).status_code == 200
    assert client.get("/api/auth/me", headers=h).status_code == 401


def test_cross_workspace_access_is_denied(client, stub_url):
    a, ra = _register(client)
    b, _ = _register(client)
    app = _app(client, a)
    key_id = _key(client, a, app["id"])["api_key"]["id"]
    _provider(client, a, stub_url)
    client.post("/api/providers/groq/test", headers=a)
    assert client.patch(f"/api/tenants/{app['id']}", headers=b, json={"rpm_limit": 1}).status_code == 404
    assert client.delete(f"/api/keys/{key_id}", headers=b).status_code == 404
    assert client.get(f"/api/requests/recent?tenant_id={app['id']}", headers=b).status_code == 403
    assert client.post("/api/keys", headers=b, json={"tenant_id": app["id"], "name": "xx"}).status_code == 403
    assert client.get("/api/providers/credentials", headers=b).json()["count"] == 0
    assert client.get("/api/providers/health", headers=b).json()["last_tests"] == {}
    spoof = {**b, "X-Workspace-Id": ra["workspace"]["id"]}
    assert client.get("/api/tenants", headers=spoof).status_code == 403
    assert client.delete("/api/keys/not-a-uuid", headers=a).status_code == 400


def test_global_provider_key_never_sent_to_custom_url(client, stub_url, monkeypatch):
    monkeypatch.setattr(m.get_router()._settings, "groq_api_key", "OPERATOR-SECRET")
    h, _ = _register(client)
    client.post("/api/providers/credentials", headers=h, json={"provider": "groq", "base_url": stub_url})
    result = client.post("/api/providers/groq/test", headers=h).json()
    assert result["configured"] is False


def test_private_base_url_rejected_when_disallowed(client, monkeypatch):
    monkeypatch.setattr(m.settings, "allow_private_provider_urls", False)
    h, _ = _register(client)
    for url in ("http://example.com/v1", "https://127.0.0.1/v1", "https://169.254.169.254/latest", "file:///etc/passwd"):
        r = client.post("/api/providers/credentials", headers=h, json={"provider": "ollama", "base_url": url})
        assert r.status_code == 400, url


def test_cache_does_not_serve_near_duplicate_or_stale_policy(client, stub_url):
    h, _ = _register(client)
    app = _app(client, h, routing_mode="quality", cache_threshold=0.5)
    key = _key(client, h, app["id"])["raw_api_key"]
    _provider(client, h, stub_url)
    base = "Is it safe to give ibuprofen to a patient with kidney disease? Explain."
    assert _chat(client, key, base).json()["aegis"]["cache_hit"] is False
    assert _chat(client, key, base.replace("safe", "unsafe")).json()["aegis"]["cache_hit"] is False
    client.patch(f"/api/tenants/{app['id']}", headers=h, json={"primary_model": "gpt-4o-mini", "fallback_model": "openai/gpt-oss-20b", "routing_mode": "cost"})
    assert _chat(client, key, base).json()["aegis"]["cache_hit"] is False


def test_provider_failure_releases_budget_and_is_logged(client, stub_url):
    h, _ = _register(client)
    app = _app(client, h)
    key = _key(client, h, app["id"])["raw_api_key"]
    _provider(client, h, stub_url)
    r = _chat(client, key, "please FAIL")
    assert r.status_code == 503
    assert STUB_KEY not in r.text
    assert _requests(client, h, app["id"])[0]["status"] == "error"
    with m.get_repo()._conn_factory() as conn, conn.cursor() as cur:
        cur.execute("SELECT status FROM budget_reservations WHERE tenant_id = %s", (app["id"],))
        assert [x["status"] for x in cur.fetchall()] == ["released"]


@pytest.mark.parametrize("prompt,status", [("stream ok", "success"), ("TRUNCATE me", "error")])
def test_streaming_status(client, stub_url, prompt, status):
    h, _ = _register(client)
    app = _app(client, h)
    key = _key(client, h, app["id"])["raw_api_key"]
    _provider(client, h, stub_url)
    r = _chat(client, key, prompt, stream=True)
    assert r.status_code == 200 and "one " in r.text
    assert ("[DONE]" in r.text) is (status == "success")
    assert ("upstream_error" in r.text) is (status == "error")
    row = _requests(client, h, app["id"])[0]
    assert row["status"] == status and float(row["cost_usd"]) > 0


def test_client_disconnect_mid_stream_is_still_charged(client, stub_url):
    h, _ = _register(client)
    app = _app(client, h)
    key = _key(client, h, app["id"])["raw_api_key"]
    _provider(client, h, stub_url)

    async def run():
        req = m.ChatCompletionRequest(stream=True, messages=[{"role": "user", "content": "disconnect"}])
        resp = await m.chat_completions(req, authorization=None, x_api_key=key)
        await resp.body_iterator.__anext__()
        await resp.body_iterator.aclose()

    asyncio.run(run())
    row = _requests(client, h, app["id"])[0]
    assert row["status"] == "error" and float(row["cost_usd"]) > 0


def test_concurrent_reservations_cannot_exceed_budget(client):
    h, _ = _register(client)
    app = _app(client, h, daily_budget_usd=0.05)
    repo = m.get_repo()
    with ThreadPoolExecutor(20) as pool:
        got = list(pool.map(lambda _: repo.reserve_daily_budget(app["id"], 0.01), range(20)))
    assert sum(1 for g in got if g) == 5


def test_log_purge_cannot_reset_daily_budget(client):
    h, _ = _register(client)
    app = _app(client, h)
    m.get_repo().record_request(
        tenant_id=app["id"], model_requested="auto", model_used="x", provider="groq", cache_hit=False,
        guardrail_status="passed", prompt_tokens=1, completion_tokens=1, cost_usd=5, latency_ms=1, status="success",
    )
    assert client.post("/api/privacy/purge?retention_days=0", headers=h).status_code == 200
    assert m.get_repo().get_daily_spend(app["id"]) == 5.0


def _recommendation(c, h):
    app = _app(c, h, routing_mode="quality")
    return app, c.post("/api/finops/analyze", headers=h, json={"tenant_id": app["id"]}).json()


def test_concurrent_approvals_apply_once(client):
    h, reg = _register(client)
    _, rec = _recommendation(client, h)
    repo, ws = m.get_repo(), reg["workspace"]["id"]
    with ThreadPoolExecutor(8) as pool:
        out = list(pool.map(
            lambda _: repo.approve_recommendation_atomic(rec_id=rec["id"], workspace_id=ws, decision="approved"),
            range(8),
        ))
    assert sum(1 for o in out if not o.get("already_decided")) == 1
    audits = [a for a in repo.list_admin_audit_logs(ws) if a["action"] == "finops.recommendation_approved"]
    assert len(audits) == 1


def test_rejection_leaves_policy_unchanged_and_other_workspace_cannot_decide(client):
    h, _ = _register(client)
    other, _ = _register(client)
    app, rec = _recommendation(client, h)
    url = f"/api/finops/recommendations/{rec['id']}/approve"
    assert client.post(url, headers=other, json={"decision": "approved"}).status_code == 404
    assert client.post(url, headers=h, json={"decision": "rejected"}).json()["status"] == "rejected"
    assert m.get_repo().get_tenant(app["id"])["routing_mode"] == "quality"


def test_concurrent_owner_removal_keeps_one_owner(client):
    h, reg = _register(client)
    _, other = _register(client)
    repo, ws = m.get_repo(), reg["workspace"]["id"]
    ids = [reg["user"]["id"], other["user"]["id"]]
    repo.add_workspace_member(workspace_id=ws, user_id=ids[1], role="owner")
    with ThreadPoolExecutor(2) as pool:
        out = sorted(pool.map(lambda u: repo.remove_workspace_member(workspace_id=ws, user_id=u), ids))
    assert out == ["last_owner", "removed"]


def test_redis_down_fails_closed_for_rate_limit_when_configured():
    from app.rate_limiter import RateLimiterUnavailableError, SlidingWindowRateLimiter

    with pytest.raises(RateLimiterUnavailableError):
        SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:1", fail_open=False).check_and_consume("t", 5)


def test_redis_rate_limit_is_atomic(client):
    limiter, tenant = m.get_rate_limiter(), uuid.uuid4().hex
    with ThreadPoolExecutor(20) as pool:
        got = list(pool.map(lambda _: limiter.check_and_consume(tenant, 5)[0], range(20)))
    assert sum(got) == 5
