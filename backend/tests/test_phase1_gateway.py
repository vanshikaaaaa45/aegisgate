"""Phase 1 tests: Health, pricing, circuit-breaker failover, tenant auth, and OpenAI-compatible API."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import main as main_module
from app.config import Settings
from app.pricing import calculate_cost_usd, estimate_tokens
from app.providers import ProviderRouter
from app.tenants_repo import hash_api_key


class InMemoryTenantRepo:
    def __init__(self) -> None:
        self.users: dict[str, dict] = {}
        self.workspaces: dict[str, dict] = {}
        self.memberships: list[dict] = []
        self.tenants: dict[str, dict] = {}
        self.api_keys: dict[str, dict] = {}
        self.audit_logs: list[dict] = []
        self.requests: list[dict] = []
        self.revoked_tokens: set[str] = set()
        self.provider_configs: dict[tuple[str, str], dict] = {}
        self.reservations: dict[str, dict] = {}
        self.guardrail_events: list[dict] = []
        self.recommendations: dict[str, dict] = {}

    def create_user_and_workspace(self, *, email: str, full_name: str, password_hash: str, workspace_name: str):
        uid = str(uuid.uuid4())
        wid = str(uuid.uuid4())
        clean_email = email.strip().lower()
        user = {"id": uid, "email": clean_email, "full_name": full_name, "password_hash": password_hash, "is_active": True}
        ws = {"id": wid, "name": workspace_name or "Workspace", "slug": f"ws-{wid[:6]}", "owner_user_id": uid}
        self.users[uid] = user
        self.workspaces[wid] = ws
        self.memberships.append({"workspace_id": wid, "user_id": uid, "role": "owner"})
        safe_user = {k: v for k, v in user.items() if k != "password_hash"}
        return {"user": safe_user, "workspace": ws, "role": "owner"}

    def get_user_by_email(self, email: str):
        clean = email.strip().lower()
        for u in self.users.values():
            if u["email"] == clean:
                return dict(u)
        return None

    def list_user_workspaces(self, user_id: str):
        out = []
        for m in self.memberships:
            if m["user_id"] == user_id:
                w = self.workspaces[m["workspace_id"]]
                out.append({**w, "role": m["role"]})
        return out

    def get_workspace_membership(self, *, user_id: str, workspace_id: str):
        for m in self.memberships:
            if m["user_id"] == user_id and m["workspace_id"] == workspace_id:
                u = self.users[user_id]
                w = self.workspaces[workspace_id]
                return {
                    "workspace_id": workspace_id,
                    "user_id": user_id,
                    "role": m["role"],
                    "email": u["email"],
                    "full_name": u["full_name"],
                    "user_active": u["is_active"],
                    "workspace_name": w["name"],
                }
        return None

    def list_workspace_members(self, workspace_id: str):
        out = []
        for m in self.memberships:
            if m["workspace_id"] == workspace_id:
                u = self.users[m["user_id"]]
                out.append({"user_id": u["id"], "email": u["email"], "full_name": u["full_name"], "role": m["role"], "is_active": u["is_active"]})
        return out

    def add_workspace_member(self, *, workspace_id: str, user_id: str, role: str):
        for m in self.memberships:
            if m["workspace_id"] == workspace_id and m["user_id"] == user_id:
                if m["role"] == "owner" and role != "owner":
                    owners = [x for x in self.memberships if x["workspace_id"] == workspace_id and x["role"] == "owner"]
                    if len(owners) <= 1:
                        raise ValueError("Cannot demote the last owner of the workspace")
                m["role"] = role
                return dict(m)
        rec = {"workspace_id": workspace_id, "user_id": user_id, "role": role}
        self.memberships.append(rec)
        return dict(rec)

    def record_admin_audit(self, **kwargs):
        self.audit_logs.insert(0, {"id": str(uuid.uuid4()), "created_at": datetime.now(timezone.utc).isoformat(), **kwargs})

    def list_admin_audit_logs(self, workspace_id: str, limit: int = 50):
        return [l for l in self.audit_logs if l["workspace_id"] == workspace_id][:limit]

    def create_tenant(self, **kwargs):
        tid = str(uuid.uuid4())
        wid = kwargs.get("workspace_id")
        raw = f"ag_live_test_{tid[:8]}"
        kh = hash_api_key(raw)
        t = {
            "id": tid,
            "workspace_id": wid,
            "name": kwargs["name"],
            "api_key_hash": kh,
            "key_prefix": raw[:16] + "...",
            "rpm_limit": kwargs.get("rpm_limit", 60),
            "daily_budget_usd": kwargs.get("daily_budget_usd", 10.0),
            "primary_model": kwargs.get("primary_model", "openai/gpt-oss-120b"),
            "fallback_model": kwargs.get("fallback_model", "openai/gpt-oss-20b"),
            "routing_mode": kwargs.get("routing_mode", "auto"),
            "cache_threshold": kwargs.get("cache_threshold", 0.90),
            "is_active": True,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self.tenants[tid] = t
        if wid:
            kid = str(uuid.uuid4())
            self.api_keys[kid] = {
                "id": kid,
                "workspace_id": wid,
                "tenant_id": tid,
                "tenant_name": t["name"],
                "name": f"{t['name']}-default",
                "key_hash": kh,
                "key_prefix": t["key_prefix"],
                "scopes": ["chat:completions"],
                "is_active": True,
                "expires_at": None,
                "last_used_at": None,
                "created_at": t["created_at"],
            }
        return {"tenant": dict(t), "raw_api_key": raw}

    def authenticate_key(self, raw_key: str):
        kh = hash_api_key(raw_key)
        now = datetime.now(timezone.utc)
        for k in self.api_keys.values():
            if k["key_hash"] == kh:
                if not k["is_active"]:
                    return None
                if k["expires_at"] is not None and k["expires_at"] <= now:
                    return None
                t = self.tenants.get(k["tenant_id"])
                if t and t["is_active"]:
                    k["last_used_at"] = now.isoformat()
                    return {**t, "api_key_id": k["id"], "key_scopes": k["scopes"]}
                return None
        return None

    def list_tenants(self, workspace_id=None):
        return [dict(t) for t in self.tenants.values() if not workspace_id or t.get("workspace_id") == workspace_id]

    def get_tenant(self, tenant_id: str, workspace_id=None):
        t = self.tenants.get(tenant_id)
        if not t:
            return None
        if workspace_id and t.get("workspace_id") != workspace_id:
            return None
        return dict(t)

    def create_api_key(self, *, workspace_id: str, tenant_id: str, name: str, scopes=None, expires_at=None, created_by=None):
        kid = str(uuid.uuid4())
        raw = f"ag_live_key_{kid[:8]}"
        k = {
            "id": kid,
            "workspace_id": workspace_id,
            "tenant_id": tenant_id,
            "tenant_name": self.tenants[tenant_id]["name"],
            "name": name,
            "key_hash": hash_api_key(raw),
            "key_prefix": raw[:16] + "...",
            "scopes": scopes or ["chat:completions"],
            "is_active": True,
            "expires_at": expires_at,
            "last_used_at": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self.api_keys[kid] = k
        safe = {kk: vv for kk, vv in k.items() if kk != "key_hash"}
        return {"api_key": safe, "raw_api_key": raw}

    def list_api_keys(self, workspace_id: str):
        return [{kk: vv for kk, vv in k.items() if kk != "key_hash"} for k in self.api_keys.values() if k["workspace_id"] == workspace_id]

    def rotate_api_key(self, key_id: str, workspace_id: str, created_by=None):
        old = self.api_keys.get(key_id)
        if not old or old["workspace_id"] != workspace_id or not old["is_active"]:
            return None
        old["is_active"] = False
        old["revoked_at"] = datetime.now(timezone.utc).isoformat()
        return self.create_api_key(
            workspace_id=workspace_id,
            tenant_id=old["tenant_id"],
            name=old["name"],
            scopes=old["scopes"],
            expires_at=old["expires_at"],
            created_by=created_by,
        )

    def revoke_api_key(self, key_id: str, workspace_id: str):
        k = self.api_keys.get(key_id)
        if not k or k["workspace_id"] != workspace_id:
            return False
        k["is_active"] = False
        k["revoked_at"] = datetime.now(timezone.utc).isoformat()
        return True

    def update_tenant_policy(self, tenant_id: str, workspace_id=None, **kwargs):
        t = self.tenants.get(tenant_id)
        if not t or (workspace_id and t.get("workspace_id") != workspace_id):
            return None
        for k, v in kwargs.items():
            if v is not None:
                t[k] = v
        return dict(t)

    def purge_workspace_logs(self, *, workspace_id: str, retention_days: int = 30, scrub_previews_only: bool = False):
        tids = self._ws_tids(workspace_id) or set()
        if scrub_previews_only:
            n = 0
            for r in self.requests:
                if r["tenant_id"] in tids:
                    r["prompt_preview"] = ""
                    n += 1
            return {"scrubbed_requests": n, "deleted_requests": 0, "deleted_guardrail_events": 0}
        if retention_days == 0:
            before_r = len(self.requests)
            before_e = len(self.guardrail_events)
            self.requests = [r for r in self.requests if r["tenant_id"] not in tids]
            self.guardrail_events = [e for e in self.guardrail_events if e["tenant_id"] not in tids]
            return {
                "scrubbed_requests": 0,
                "deleted_requests": before_r - len(self.requests),
                "deleted_guardrail_events": before_e - len(self.guardrail_events),
            }
        return {"scrubbed_requests": 0, "deleted_requests": 0, "deleted_guardrail_events": 0}

    def get_daily_spend(self, tenant_id: str) -> float:
        return sum(r["cost_usd"] for r in self.requests if r["tenant_id"] == tenant_id)

    def reserve_daily_budget(self, tenant_id: str, estimated_usd: float):
        t = self.tenants.get(tenant_id)
        if not t:
            return None
        budget = float(t.get("daily_budget_usd") or 0.0)
        spend = self.get_daily_spend(tenant_id)
        reserved = sum(
            r["reserved_usd"] for r in self.reservations.values()
            if r["tenant_id"] == tenant_id and r["status"] == "reserved"
        )
        est = max(0.0, float(estimated_usd))
        if spend + reserved >= budget or spend + reserved + est > budget:
            return None
        rid = str(uuid.uuid4())
        self.reservations[rid] = {"tenant_id": tenant_id, "reserved_usd": est, "status": "reserved"}
        return rid

    def extend_budget_reservation(self, reservation_id):
        pass

    def reconcile_budget_reservation(self, reservation_id):
        if reservation_id and reservation_id in self.reservations:
            self.reservations[reservation_id]["status"] = "reconciled"

    def release_budget_reservation(self, reservation_id):
        if reservation_id and reservation_id in self.reservations:
            self.reservations[reservation_id]["status"] = "released"

    def get_analytics_timeseries(self, tenant_id=None, workspace_id=None, window_hours: int = 24):
        rows = self.get_recent_requests(tenant_id=tenant_id, workspace_id=workspace_id, limit=500)
        lats = sorted(float(r.get("latency_ms") or 0.0) for r in rows if float(r.get("latency_ms") or 0.0) > 0)
        def pct(vals, p):
            if not vals:
                return 0.0
            return round(vals[min(len(vals) - 1, int(round((p / 100.0) * (len(vals) - 1))))], 2)
        total = len(rows)
        errors = sum(1 for r in rows if r.get("status") in ("error", "blocked"))
        by_provider = {}
        by_model = {}
        for r in rows:
            prov = str(r.get("provider") or "unknown")
            mod = str(r.get("model_used") or "unknown")
            toks = int(r.get("prompt_tokens") or 0) + int(r.get("completion_tokens") or 0)
            cost = float(r.get("cost_usd") or 0.0)
            p_entry = by_provider.setdefault(prov, {"provider": prov, "requests": 0, "tokens": 0, "cost_usd": 0.0, "errors": 0})
            p_entry["requests"] += 1
            p_entry["tokens"] += toks
            p_entry["cost_usd"] = round(p_entry["cost_usd"] + cost, 6)
            if r.get("status") in ("error", "blocked"):
                p_entry["errors"] += 1
            m_entry = by_model.setdefault(mod, {"model": mod, "provider": prov, "requests": 0, "tokens": 0, "cost_usd": 0.0})
            m_entry["requests"] += 1
            m_entry["tokens"] += toks
            m_entry["cost_usd"] = round(m_entry["cost_usd"] + cost, 6)
        return {
            "window_hours": window_hours,
            "percentile_method": "in_memory_test",
            "total_requests": total,
            "upstream_success": sum(1 for r in rows if r.get("status") == "success" and not r.get("cache_hit")),
            "cached_requests": sum(1 for r in rows if r.get("cache_hit")),
            "error_requests": sum(1 for r in rows if r.get("status") == "error"),
            "blocked_requests": sum(1 for r in rows if r.get("status") == "blocked"),
            "total_prompt_tokens": sum(int(r.get("prompt_tokens") or 0) for r in rows),
            "total_completion_tokens": sum(int(r.get("completion_tokens") or 0) for r in rows),
            "total_tokens": sum(int(r.get("prompt_tokens") or 0) + int(r.get("completion_tokens") or 0) for r in rows),
            "error_rate_pct": round((errors / total) * 100, 2) if total else 0.0,
            "latency_percentiles": {
                "p50_ms": pct(lats, 50),
                "p95_ms": pct(lats, 95),
                "p99_ms": pct(lats, 99),
                "avg_ms": round(sum(lats) / len(lats), 2) if lats else 0.0,
            },
            "series": [],
            "by_provider": list(by_provider.values()),
            "by_model": list(by_model.values()),
        }

    def record_request(self, **kwargs):
        self.requests.append({"id": str(uuid.uuid4()), "created_at": datetime.now(timezone.utc).isoformat(), **kwargs})

    def record_guardrail_event(self, **kwargs):
        self.guardrail_events.append({"id": str(uuid.uuid4()), "created_at": datetime.now(timezone.utc).isoformat(), **kwargs})

    def revoke_token(self, *, jti: str, user_id: str, exp_ts: int) -> None:
        if jti:
            self.revoked_tokens.add(jti)

    def upsert_workspace_provider(self, *, workspace_id: str, provider: str, api_key_enc: str, key_hint: str, base_url: str = "", is_enabled: bool = True):
        existing = self.provider_configs.get((workspace_id, provider), {})
        cfg = {
            "id": existing.get("id") or str(uuid.uuid4()),
            "workspace_id": workspace_id,
            "provider": provider,
            "api_key_enc": api_key_enc or existing.get("api_key_enc", ""),
            "key_hint": key_hint or existing.get("key_hint", ""),
            "base_url": base_url or existing.get("base_url", ""),
            "is_enabled": is_enabled,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }
        self.provider_configs[(workspace_id, provider)] = cfg
        return {k: v for k, v in cfg.items() if k != "api_key_enc"}

    def list_workspace_providers(self, workspace_id: str, include_secrets: bool = False):
        rows = [dict(v) for (ws, _), v in self.provider_configs.items() if ws == workspace_id]
        if not include_secrets:
            return [{k: v for k, v in r.items() if k != "api_key_enc"} for r in rows]
        return rows

    def is_token_revoked(self, jti: str) -> bool:
        return bool(jti and jti in self.revoked_tokens)

    def remove_workspace_member(self, *, workspace_id: str, user_id: str) -> str:
        match = next((m for m in self.memberships if m["workspace_id"] == workspace_id and m["user_id"] == user_id), None)
        if not match:
            return "not_found"
        if match["role"] == "owner":
            owners = [m for m in self.memberships if m["workspace_id"] == workspace_id and m["role"] == "owner"]
            if len(owners) <= 1:
                return "last_owner"
        self.memberships = [m for m in self.memberships if not (m["workspace_id"] == workspace_id and m["user_id"] == user_id)]
        return "removed"

    def _ws_tids(self, workspace_id):
        if not workspace_id:
            return None
        return {tid for tid, t in self.tenants.items() if t.get("workspace_id") == workspace_id}

    def list_guardrail_events(self, tenant_id=None, workspace_id=None, limit: int = 30):
        tids = self._ws_tids(workspace_id)
        rows = [
            e for e in self.guardrail_events
            if (not tenant_id or e["tenant_id"] == tenant_id) and (tids is None or e["tenant_id"] in tids)
        ]
        return rows[:limit]

    def get_recent_requests(self, tenant_id=None, workspace_id=None, limit: int = 25):
        tids = self._ws_tids(workspace_id)
        rows = [
            r for r in self.requests
            if (not tenant_id or r["tenant_id"] == tenant_id) and (tids is None or r["tenant_id"] in tids)
        ]
        return rows[-limit:]

    def save_recommendation(self, **kwargs):
        rid = str(uuid.uuid4())
        rec = {
            "id": rid,
            "status": "awaiting_approval",
            "human_comment": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
            **kwargs,
        }
        self.recommendations[rid] = rec
        return dict(rec)

    def get_recommendation(self, rec_id: str, workspace_id=None):
        rec = self.recommendations.get(rec_id)
        if not rec:
            return None
        if workspace_id and rec.get("workspace_id") != workspace_id:
            return None
        return dict(rec)

    def list_recommendations(self, workspace_id=None, limit: int = 20):
        return [
            dict(r) for r in self.recommendations.values()
            if not workspace_id or r.get("workspace_id") == workspace_id
        ][:limit]

    def resolve_recommendation(
        self,
        rec_id: str,
        *,
        status: str,
        human_comment: str = "",
        after_policy=None,
        approved_by_user_id=None,
        approved_by_email=None,
    ):
        rec = self.recommendations.get(rec_id)
        if not rec or rec.get("status") != "awaiting_approval":
            return None
        rec["status"] = status
        rec["human_comment"] = human_comment
        if after_policy is not None:
            rec["after_policy"] = after_policy
        rec["approved_by_user_id"] = approved_by_user_id
        rec["approved_by_email"] = approved_by_email
        rec["decided_at"] = datetime.now(timezone.utc).isoformat()
        return dict(rec)

    def approve_recommendation_atomic(
        self,
        *,
        rec_id: str,
        workspace_id: str,
        decision: str,
        human_comment: str = "",
        actor_user_id=None,
        actor_email=None,
    ):
        rec = self.recommendations.get(rec_id)
        if not rec or rec.get("workspace_id") != workspace_id:
            return None
        if rec.get("status") != "awaiting_approval":
            return {"already_decided": True, **dict(rec)}
        policy = rec.get("proposed_policy") or {}
        target_tid = policy.get("tenant_id") or rec.get("tenant_id")
        after_policy = None
        if decision == "approved" and target_tid:
            updated_t = self.update_tenant_policy(
                str(target_tid),
                workspace_id=workspace_id,
                routing_mode=policy.get("routing_mode"),
                cache_threshold=policy.get("cache_threshold"),
            )
            if updated_t:
                after_policy = {
                    "tenant_id": str(target_tid),
                    "routing_mode": updated_t.get("routing_mode"),
                    "cache_threshold": updated_t.get("cache_threshold"),
                }
        return self.resolve_recommendation(
            rec_id,
            status=decision,
            human_comment=human_comment,
            after_policy=after_policy,
            approved_by_user_id=actor_user_id,
            approved_by_email=actor_email,
        )

    def get_analytics_summary(self, tenant_id=None, workspace_id=None):
        tids = self._ws_tids(workspace_id)
        rows = [
            r for r in self.requests
            if (not tenant_id or r["tenant_id"] == tenant_id) and (tids is None or r["tenant_id"] in tids)
        ]
        total = len(rows)
        hits = sum(1 for r in rows if r["cache_hit"])
        return {
            "total_requests": total,
            "cache_hits": hits,
            "cache_hit_rate_pct": round((hits / total) * 100.0, 1) if total else 0.0,
            "blocked_requests": sum(1 for r in rows if r["guardrail_status"] == "blocked"),
            "failed_requests": sum(1 for r in rows if r["status"] == "error"),
            "total_tokens": sum(r["prompt_tokens"] + r["completion_tokens"] for r in rows),
            "total_cost_usd": round(sum(r["cost_usd"] for r in rows), 8),
            "avg_latency_ms": round(sum(r["latency_ms"] for r in rows) / total, 2) if total else 0.0,
            "breakdown": [],
        }

    def delete_tenant(self, tenant_id, workspace_id=None):
        t = self.tenants.get(tenant_id)
        if not t or (workspace_id and t.get("workspace_id") != workspace_id):
            return False
        del self.tenants[tenant_id]
        return True


def auth_headers_for(client: TestClient, email: str = "owner@aegis.test", ws_name: str = "Test Workspace") -> dict[str, str]:
    resp = client.post(
        "/api/auth/register",
        json={"email": email, "password": "StrongPassword123!", "full_name": "Test Owner", "workspace_name": ws_name},
    )
    assert resp.status_code == 201, resp.text
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


def test_pricing_helpers():
    assert estimate_tokens("hello world") == 3
    assert calculate_cost_usd("ollama/llama3.2", 1000, 1000) == 0.0
    c_big = calculate_cost_usd("openai/gpt-oss-120b", 1000, 1000)
    c_small = calculate_cost_usd("openai/gpt-oss-20b", 1000, 1000)
    assert c_big > c_small > 0


@pytest.mark.anyio
async def test_router_smart_selection_and_circuit_breaker_failover():
    calls: list[str] = []

    async def fake_transport(provider, model, messages, temp, max_tok):
        calls.append(model)
        if model == "openai/gpt-oss-120b":
            raise RuntimeError("HTTP 429 rate limit")
        return {"content": f"ok from {model}", "prompt_tokens": 12, "completion_tokens": 8, "provider": provider}

    router = ProviderRouter(
        settings=Settings(circuit_failure_threshold=2, circuit_recovery_seconds=60),
        transport_fn=fake_transport,
    )
    tenant = {
        "primary_model": "openai/gpt-oss-120b",
        "fallback_model": "openai/gpt-oss-20b",
        "routing_mode": "auto",
    }

    # Short simple prompt routes directly to fast/cheap fallback_model
    res_simple = await router.complete_with_fallback(
        tenant=tenant,
        requested_model="auto",
        messages=[{"role": "user", "content": "Hi"}],
    )
    assert res_simple["model_used"] == "openai/gpt-oss-20b"
    assert res_simple["fallback_triggered"] is False

    # Complex prompt tries primary 120b -> fails -> fails over to 20b
    for _ in range(2):
        res_complex = await router.complete_with_fallback(
            tenant=tenant,
            requested_model="auto",
            messages=[{"role": "user", "content": "Please architect and compare a multi-region distributed cache"}],
        )
        assert res_complex["model_used"] == "openai/gpt-oss-20b"
        assert res_complex["fallback_triggered"] is True

    # After 2 failures, 120b circuit is OPEN and skipped without calling upstream
    snap = {s["target"]: s["circuit_state"] for s in router.get_health_snapshot()}
    assert snap["groq:openai/gpt-oss-120b"] == "OPEN"
    calls.clear()
    res_after_open = await router.complete_with_fallback(
        tenant=tenant,
        requested_model="auto",
        messages=[{"role": "user", "content": "Please architect a new system"}],
    )
    assert calls == ["openai/gpt-oss-20b"]
    assert res_after_open["fallback_triggered"] is True


def test_health_and_ready_endpoints(monkeypatch):
    client = TestClient(main_module.app)
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["service"] == "aegisgate"

    monkeypatch.setattr(main_module, "check_db_health", lambda: (True, "connected"))
    monkeypatch.setattr(main_module, "check_redis_health", lambda: (True, "connected"))
    assert client.get("/ready").status_code == 200

    monkeypatch.setattr(main_module, "check_redis_health", lambda: (False, "connection refused"))
    assert client.get("/ready").status_code == 503


def test_tenant_auth_budget_and_openai_chat_completions(monkeypatch):
    repo = InMemoryTenantRepo()
    router = ProviderRouter(settings=Settings(groq_api_key="", openai_api_key="", allow_dev_mock_mode=True))
    monkeypatch.setattr(main_module, "get_repo", lambda: repo)
    monkeypatch.setattr(main_module, "get_router", lambda: router)

    client = TestClient(main_module.app)
    hdrs = auth_headers_for(client)

    # Missing key rejected
    no_auth = client.post("/v1/chat/completions", json={"messages": [{"role": "user", "content": "hello"}]})
    assert no_auth.status_code == 401

    # Create tenant
    created = client.post("/api/tenants", headers=hdrs, json={"name": "support-bot", "daily_budget_usd": 5.0})
    assert created.status_code == 201
    raw_key = created.json()["raw_api_key"]
    tid = created.json()["tenant"]["id"]

    # Valid completion
    resp = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {raw_key}"},
        json={"model": "auto", "messages": [{"role": "user", "content": "Reset password?"}]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["object"] == "chat.completion"
    assert body["choices"][0]["message"]["role"] == "assistant"
    assert body["aegis"]["tenant"] == "support-bot"

    # Upstream primary failure triggers automatic fallback
    router = main_module.get_router()
    orig_upstream = router._call_upstream
    async def _fail_first(provider, model, *args, **kwargs):
        if model == "openai/gpt-oss-120b":
            raise RuntimeError("Upstream 503")
        return await orig_upstream(provider, model, *args, **kwargs)
    monkeypatch.setattr(router, "_call_upstream", _fail_first)

    fb_resp = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": raw_key},
        json={
            "model": "auto",
            "messages": [{"role": "user", "content": "Architect a high-throughput RAG system"}],
        },
    )
    assert fb_resp.status_code == 200
    assert fb_resp.json()["aegis"]["fallback_triggered"] is True
    monkeypatch.setattr(router, "_call_upstream", orig_upstream)

    # Analytics reflects both requests
    summary = client.get("/api/analytics/summary", headers=hdrs, params={"tenant_id": tid}).json()
    assert summary["total_requests"] == 2

    # Enforce budget exceeded -> 429
    repo.tenants[tid]["daily_budget_usd"] = 0.0000001
    over = client.post(
        "/v1/chat/completions",
        headers={"X-API-Key": raw_key},
        json={"messages": [{"role": "user", "content": "blocked by budget"}]},
    )
    assert over.status_code == 429

