"""Milestone 8 unit tests: Python SDK, audit log export, policy templates, roles, governance overview."""

from __future__ import annotations

import csv
import io
import json
import sys
from pathlib import Path

import httpx
from fastapi.testclient import TestClient

from app import main as main_module
from app.providers import ProviderRouter
from app.rate_limiter import SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from tests.test_phase1_gateway import InMemoryTenantRepo, auth_headers_for


def _setup(monkeypatch):
    repo = InMemoryTenantRepo()
    cache = SemanticCache(redis_url="redis://127.0.0.1:59999")
    limiter = SlidingWindowRateLimiter(redis_url="redis://127.0.0.1:59999")

    async def _transport(provider, model, messages, temp, max_tok):
        return {"content": "ok", "prompt_tokens": 10, "completion_tokens": 5, "provider": provider}

    router = ProviderRouter(transport_fn=_transport)
    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)
    monkeypatch.setattr(main_module, "get_semantic_cache", lambda: cache)
    monkeypatch.setattr(main_module, "get_rate_limiter", lambda: limiter)
    return TestClient(main_module.app), repo


def test_python_sdk_chat_render_and_trace():
    sdk_root = str(Path(__file__).resolve().parents[2] / "sdks" / "python")
    if sdk_root not in sys.path:
        sys.path.insert(0, sdk_root)
    from aegisgate_sdk import AegisGateClient

    seen: list[tuple[str, str, str | None, str | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.method,
                request.url.path,
                request.headers.get("x-api-key") or request.headers.get("authorization"),
                request.headers.get("x-workspace-id"),
            )
        )
        if request.url.path == "/v1/chat/completions":
            return httpx.Response(200, json={"id": "req_123", "choices": [{"message": {"content": "hello"}}]})
        if request.url.path == "/api/prompts/p1/render":
            body = json.loads(request.content.decode())
            return httpx.Response(200, json={"rendered": f"hi {body['variables']['name']}"})
        if request.url.path == "/api/observability/traces/req_123":
            return httpx.Response(200, json={"request_id": "req_123", "status_code": 200})
        return httpx.Response(404, json={"detail": "not found"})

    client = AegisGateClient(
        "https://gateway.local",
        api_key="ag_live_abc",
        bearer_token="jwt_tok",
        workspace_id="ws_sdk",
        transport=httpx.MockTransport(_handler),
    )
    chat = client.chat_completions(messages=[{"role": "user", "content": "hi"}], model="auto")
    rendered = client.render_prompt("p1", variables={"name": "Aegis"})
    trace = client.get_trace("req_123")

    assert chat["id"] == "req_123"
    assert rendered["rendered"] == "hi Aegis"
    assert trace["status_code"] == 200
    assert seen[0] == ("POST", "/v1/chat/completions", "ag_live_abc", "ws_sdk")
    assert seen[1] == ("POST", "/api/prompts/p1/render", "Bearer jwt_tok", "ws_sdk")
    assert seen[2] == ("GET", "/api/observability/traces/req_123", "Bearer jwt_tok", "ws_sdk")


def test_audit_logs_export_csv_and_json_workspace_scoped(monkeypatch):
    client, _ = _setup(monkeypatch)
    h_a = auth_headers_for(client, email="m8_a@aegis.test", ws_name="WS-A")
    h_b = auth_headers_for(client, email="m8_b@aegis.test", ws_name="WS-B")

    r_a = client.post("/api/governance/apply-template", headers=h_a, json={"template_id": "cost_saver"})
    assert r_a.status_code == 200
    r_b = client.post("/api/governance/apply-template", headers=h_b, json={"template_id": "dev_sandbox"})
    assert r_b.status_code == 200

    csv_resp = client.get("/api/audit-logs/export?format=csv", headers=h_a)
    assert csv_resp.status_code == 200
    assert "text/csv" in csv_resp.headers["content-type"]
    assert "aegisgate-audit-logs.csv" in csv_resp.headers["content-disposition"]
    rows = list(csv.DictReader(io.StringIO(csv_resp.text)))
    assert any(r["action"] == "governance.template_applied" and r["actor_email"] == "m8_a@aegis.test" for r in rows)
    assert all(r["actor_email"] != "m8_b@aegis.test" for r in rows)

    json_resp = client.get("/api/audit-logs/export?format=json", headers=h_a)
    assert json_resp.status_code == 200
    assert "aegisgate-audit-logs.json" in json_resp.headers["content-disposition"]
    payload = json_resp.json()
    assert payload["count"] >= 1
    assert all(log.get("actor_email") != "m8_b@aegis.test" for log in payload["logs"])


def test_governance_templates_roles_and_overview(monkeypatch):
    client, repo = _setup(monkeypatch)
    h_owner = auth_headers_for(client, email="m8_owner@aegis.test", ws_name="WS-Gov")

    tpls = client.get("/api/governance/policy-templates", headers=h_owner)
    assert tpls.status_code == 200
    ids = {t["id"] for t in tpls.json()["templates"]}
    assert {"strict_enterprise", "cost_saver", "dev_sandbox"} <= ids

    applied = client.post("/api/governance/apply-template", headers=h_owner, json={"template_id": "strict_enterprise"})
    assert applied.status_code == 200
    assert applied.json()["template_id"] == "strict_enterprise"
    assert applied.json()["retention"]["retention_enabled"] is True
    assert applied.json()["retention"]["retention_days"] == 30

    roles = client.get("/api/governance/roles", headers=h_owner)
    assert roles.status_code == 200
    assert "owner" in roles.json()["roles"]
    assert "viewer" in roles.json()["roles"]

    overview = client.get("/api/governance/overview", headers=h_owner)
    assert overview.status_code == 200
    assert overview.json()["workspace"]["name"] == "WS-Gov"
    assert overview.json()["current_role"] == "owner"

    # Developer cannot apply workspace-wide policy templates
    h_dev = auth_headers_for(client, email="m8_dev@aegis.test", ws_name="WS-Dev")
    dev_uid = repo.get_user_by_email("m8_dev@aegis.test")["id"]
    for m in repo.memberships:
        if m.get("user_id") == dev_uid:
            m["role"] = "developer"
    denied = client.post("/api/governance/apply-template", headers=h_dev, json={"template_id": "dev_sandbox"})
    assert denied.status_code == 403
