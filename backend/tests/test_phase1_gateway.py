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
        self.email_verification_tokens: dict[str, dict] = {}
        self.password_reset_tokens: dict[str, dict] = {}
        self.mfa_recovery_codes: dict[str, list[dict]] = {}
        self.user_sessions: dict[str, dict] = {}
        self.finops_reconciliations: list[dict] = []
        self.finops_schedule_runs: list[dict] = []
        self.prompt_templates: dict[str, dict] = {}
        self.eval_datasets: dict[str, dict] = {}
        self.eval_runs: dict[str, dict] = {}

    def create_user_and_workspace(self, *, email: str, full_name: str, password_hash: str, workspace_name: str):
        uid = str(uuid.uuid4())
        wid = str(uuid.uuid4())
        clean_email = email.strip().lower()
        user = {
            "id": uid,
            "email": clean_email,
            "full_name": full_name,
            "password_hash": password_hash,
            "is_active": True,
            "email_verified": False,
            "email_verified_at": None,
            "mfa_enabled": False,
            "mfa_secret_enc": "",
            "mfa_pending_secret_enc": "",
        }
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
            "fallback_chain": kwargs.get("fallback_chain", []),
            "routing_mode": kwargs.get("routing_mode", "auto"),
            "routing_weights": kwargs.get("routing_weights", {}),
            "routing_rules": kwargs.get("routing_rules", {}),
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

    def revert_recommendation_atomic(
        self,
        *,
        rec_id: str,
        workspace_id: str,
        actor_user_id=None,
        actor_email=None,
        comment: str = "",
    ):
        rec = self.recommendations.get(rec_id)
        if not rec or rec.get("workspace_id") != workspace_id:
            return None
        if rec.get("status") != "approved":
            return {"not_approved": True, **dict(rec)}
        before = rec.get("before_policy") or {}
        target_tid = before.get("tenant_id") or rec.get("tenant_id")
        if not target_tid or not self.get_tenant(str(target_tid), workspace_id=workspace_id):
            return {"target_missing": True}
        self.update_tenant_policy(
            str(target_tid),
            workspace_id=workspace_id,
            routing_mode=before.get("routing_mode"),
            cache_threshold=before.get("cache_threshold"),
        )
        rec["status"] = "reverted"
        rec["reverted_by_email"] = actor_email
        if comment:
            rec["human_comment"] = comment
        self.record_admin_audit(
            workspace_id=workspace_id,
            actor_user_id=actor_user_id,
            actor_email=actor_email or "",
            action="finops.recommendation_reverted",
            resource_type="finops_recommendation",
            resource_id=str(rec_id),
            details={"comment": comment, "restored_policy": before},
        )
        return dict(rec)

    def get_finops_overview(self, workspace_id: str, window_days: int = 30):
        tids = self._ws_tids(workspace_id) or set()
        apps = []
        total_budget = total_spent = total_res = 0.0
        for tid in tids:
            t = self.tenants[tid]
            budget = float(t.get("daily_budget_usd") or 0.0)
            spent = sum(float(r.get("cost_usd") or 0.0) for r in self.requests if r["tenant_id"] == tid)
            res = sum(
                float(b.get("reserved_usd") or 0.0)
                for b in self.reservations.values()
                if b["tenant_id"] == tid and b.get("status") == "active"
            )
            total_budget += budget
            total_spent += spent
            total_res += res
            apps.append({
                "tenant_id": tid,
                "name": t["name"],
                "routing_mode": t.get("routing_mode"),
                "cache_threshold": float(t.get("cache_threshold") or 0.9),
                "primary_model": t.get("primary_model"),
                "fallback_model": t.get("fallback_model"),
                "daily_budget_usd": round(budget, 6),
                "today_spent_usd": round(spent, 6),
                "active_reserved_usd": round(res, 6),
                "remaining_budget_usd": round(max(0.0, budget - spent - res), 6),
                "utilization_pct": round(min(100.0, ((spent + res) / budget) * 100.0), 1) if budget > 0 else 0.0,
            })
        reqs = [r for r in self.requests if r["tenant_id"] in tids]
        hits = sum(1 for r in reqs if r.get("cache_hit"))
        return {
            "workspace_id": workspace_id,
            "window_days": window_days,
            "total_daily_budget_usd": round(total_budget, 6),
            "total_today_spent_usd": round(total_spent, 6),
            "total_active_reserved_usd": round(total_res, 6),
            "total_remaining_budget_usd": round(max(0.0, total_budget - total_spent - total_res), 6),
            "window_requests": len(reqs),
            "window_spend_usd": round(sum(float(r.get("cost_usd") or 0.0) for r in reqs), 6),
            "provider_reported_cost_usd": round(sum(float(r.get("cost_usd") or 0.0) for r in reqs if r.get("cost_source") == "provider"), 6),
            "estimated_cost_usd": round(sum(float(r.get("cost_usd") or 0.0) for r in reqs if r.get("cost_source") != "provider"), 6),
            "unknown_price_requests": sum(1 for r in reqs if r.get("price_known") is False),
            "possible_duplicate_requests": sum(1 for r in reqs if r.get("possible_duplicate") is True),
            "cache_hits": hits,
            "cache_hit_rate_pct": round((hits / len(reqs)) * 100.0, 2) if reqs else 0.0,
            "applications": apps,
        }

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

    def get_user_by_id(self, user_id: str):
        u = self.users.get(user_id)
        return dict(u) if u else None

    def create_email_verification_token(self, user_id: str, token_hash: str, ttl_seconds: int = 86400) -> None:
        from time import time as _t
        self.email_verification_tokens[token_hash] = {"user_id": user_id, "expires_at": _t() + ttl_seconds, "used_at": None}

    def consume_email_verification_token(self, token_hash: str):
        from time import time as _t
        tok = self.email_verification_tokens.get(token_hash)
        if not tok or tok["used_at"] is not None or tok["expires_at"] <= _t():
            return None
        tok["used_at"] = _t()
        u = self.users.get(tok["user_id"])
        if not u:
            return None
        u["email_verified"] = True
        u["email_verified_at"] = datetime.now(timezone.utc).isoformat()
        return {k: v for k, v in u.items() if k not in ("password_hash", "mfa_secret_enc", "mfa_pending_secret_enc")}

    def create_password_reset_token(self, user_id: str, token_hash: str, ttl_seconds: int = 1800) -> None:
        from time import time as _t
        self.password_reset_tokens[token_hash] = {"user_id": user_id, "expires_at": _t() + ttl_seconds, "used_at": None}

    def consume_password_reset_token(self, token_hash: str, new_password_hash: str):
        from time import time as _t
        tok = self.password_reset_tokens.get(token_hash)
        if not tok or tok["used_at"] is not None or tok["expires_at"] <= _t():
            return None
        tok["used_at"] = _t()
        uid = tok["user_id"]
        if uid in self.users:
            self.users[uid]["password_hash"] = new_password_hash
        for s in self.user_sessions.values():
            if s["user_id"] == uid and s["revoked_at"] is None:
                s["revoked_at"] = _t()
                self.revoked_tokens.add(s["token_jti"])
        return uid

    def set_pending_mfa_secret(self, user_id: str, secret_enc: str) -> None:
        if user_id in self.users:
            self.users[user_id]["mfa_pending_secret_enc"] = secret_enc

    def enable_mfa(self, user_id: str, recovery_code_hashes: list[str]) -> None:
        u = self.users.get(user_id)
        if not u or not u.get("mfa_pending_secret_enc"):
            raise ValueError("No pending MFA setup found")
        u["mfa_enabled"] = True
        u["mfa_secret_enc"] = u["mfa_pending_secret_enc"]
        u["mfa_pending_secret_enc"] = ""
        self.mfa_recovery_codes[user_id] = [{"code_hash": h, "used_at": None} for h in recovery_code_hashes]

    def disable_mfa(self, user_id: str) -> None:
        if user_id in self.users:
            self.users[user_id]["mfa_enabled"] = False
            self.users[user_id]["mfa_secret_enc"] = ""
            self.users[user_id]["mfa_pending_secret_enc"] = ""
        self.mfa_recovery_codes.pop(user_id, None)

    def consume_mfa_recovery_code(self, user_id: str, code_hash: str) -> bool:
        from time import time as _t
        for c in self.mfa_recovery_codes.get(user_id, []):
            if c["code_hash"] == code_hash and c["used_at"] is None:
                c["used_at"] = _t()
                return True
        return False

    def replace_mfa_recovery_codes(self, user_id: str, recovery_code_hashes: list[str]) -> None:
        self.mfa_recovery_codes[user_id] = [{"code_hash": h, "used_at": None} for h in recovery_code_hashes]

    def create_user_session(self, *, user_id: str, workspace_id: str, token_jti: str, ip_address: str, user_agent: str, expires_at_ts: int):
        sid = str(uuid.uuid4())
        row = {
            "id": sid,
            "user_id": user_id,
            "workspace_id": workspace_id,
            "token_jti": token_jti,
            "ip_address": ip_address,
            "user_agent": user_agent,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "last_seen_at": datetime.now(timezone.utc).isoformat(),
            "expires_at": expires_at_ts,
            "revoked_at": None,
        }
        self.user_sessions[sid] = row
        return dict(row)

    def list_active_workspaces(self):
        return [dict(w) for w in self.workspaces.values()]

    def get_provider_window_spend(self, workspace_id: str, provider: str, window_days: int = 30) -> float:
        tids = self._ws_tids(workspace_id) or set()
        return round(sum(float(r.get("cost_usd") or 0.0) for r in self.requests if r["tenant_id"] in tids and r.get("provider") == provider), 6)

    def record_finops_reconciliation(self, *, workspace_id: str, provider: str, window_days: int, status: str, aegisgate_cost_usd: float, provider_cost_usd, variance_usd, details: dict):
        row = {
            "id": str(uuid.uuid4()),
            "workspace_id": workspace_id,
            "provider": provider,
            "window_days": window_days,
            "status": status,
            "aegisgate_cost_usd": aegisgate_cost_usd,
            "provider_cost_usd": provider_cost_usd,
            "variance_usd": variance_usd,
            "details": details,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self.finops_reconciliations.insert(0, row)
        return dict(row)

    def record_finops_schedule_run(self, *, workspace_id: str, recommendations_created: int, status: str = "completed", details=None):
        row = {
            "id": str(uuid.uuid4()),
            "workspace_id": workspace_id,
            "recommendations_created": recommendations_created,
            "status": status,
            "details": details or {},
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self.finops_schedule_runs.insert(0, row)
        return dict(row)

    def get_finops_intelligence(self, workspace_id: str, window_days: int = 30):
        from app.finops_agent import compute_finops_intelligence

        tids = self._ws_tids(workspace_id) or set()
        reqs = [r for r in self.requests if r["tenant_id"] in tids]
        by_day = {}
        by_model = {}
        for r in reqs:
            day = str(r.get("created_at") or "")[:10] or "2026-12-16"
            d = by_day.setdefault(day, {"day": day, "spend_usd": 0.0, "requests": 0})
            d["spend_usd"] += float(r.get("cost_usd") or 0.0)
            d["requests"] += 1
            key = (str(r.get("model_used") or ""), str(r.get("provider") or ""))
            m = by_model.setdefault(key, {"model": key[0], "provider": key[1], "requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0, "cache_hits": 0})
            m["requests"] += 1
            m["prompt_tokens"] += int(r.get("prompt_tokens") or 0)
            m["completion_tokens"] += int(r.get("completion_tokens") or 0)
            m["cost_usd"] += float(r.get("cost_usd") or 0.0)
            if r.get("cache_hit"):
                m["cache_hits"] += 1
        recons = [r for r in self.finops_reconciliations if r["workspace_id"] == workspace_id][:10]
        scheds = [s for s in self.finops_schedule_runs if s["workspace_id"] == workspace_id][:5]
        return compute_finops_intelligence(
            workspace_id=workspace_id,
            window_days=window_days,
            daily_rows=[by_day[k] for k in sorted(by_day)],
            model_rows=list(by_model.values()),
            reconciliations=recons,
            schedule_runs=scheds,
        )

    def list_prompt_templates(self, workspace_id: str, environment: str | None = None):
        out = []
        for t in self.prompt_templates.values():
            if t["workspace_id"] != workspace_id:
                continue
            if environment and t["environment"] != environment:
                continue
            versions = t["versions"]
            active = next((v for v in versions if v["version_number"] == t["active_version"]), versions[0])
            out.append({
                "id": t["id"],
                "workspace_id": workspace_id,
                "name": t["name"],
                "description": t["description"],
                "environment": t["environment"],
                "active_version": t["active_version"],
                "active_model": active["model"],
                "active_content": active["content"],
                "active_variables": active["variables"],
                "active_commit_note": active["commit_note"],
                "version_count": len(versions),
                "created_at": t["created_at"],
                "updated_at": t["updated_at"],
            })
        return out

    def get_prompt_template(self, workspace_id: str, template_id: str):
        t = self.prompt_templates.get(template_id)
        if not t or t["workspace_id"] != workspace_id:
            return None
        versions = list(reversed(t["versions"]))
        active = next((v for v in versions if v["version_number"] == t["active_version"]), versions[0])
        return {
            **t,
            "active_model": active["model"],
            "active_content": active["content"],
            "active_variables": active["variables"],
            "versions": versions,
        }

    def create_prompt_template(self, *, workspace_id: str, name: str, description: str = "", environment: str = "production", model: str = "auto", content: str, variables: list[str], commit_note: str = "Initial version", created_by=None):
        tid = str(uuid.uuid4())
        now = datetime.now(timezone.utc).isoformat()
        v1 = {
            "id": str(uuid.uuid4()),
            "template_id": tid,
            "version_number": 1,
            "model": model,
            "content": content,
            "variables": variables,
            "commit_note": commit_note,
            "created_at": now,
        }
        self.prompt_templates[tid] = {
            "id": tid,
            "workspace_id": workspace_id,
            "name": name.strip(),
            "description": description.strip(),
            "environment": environment,
            "active_version": 1,
            "created_at": now,
            "updated_at": now,
            "versions": [v1],
        }
        return self.get_prompt_template(workspace_id, tid)

    def create_prompt_version(self, *, workspace_id: str, template_id: str, model: str, content: str, variables: list[str], commit_note: str = "", environment: str | None = None, created_by=None):
        t = self.prompt_templates.get(template_id)
        if not t or t["workspace_id"] != workspace_id:
            return None
        next_v = max(v["version_number"] for v in t["versions"]) + 1
        now = datetime.now(timezone.utc).isoformat()
        t["versions"].append({
            "id": str(uuid.uuid4()),
            "template_id": template_id,
            "version_number": next_v,
            "model": model,
            "content": content,
            "variables": variables,
            "commit_note": commit_note,
            "created_at": now,
        })
        t["active_version"] = next_v
        if environment:
            t["environment"] = environment
        t["updated_at"] = now
        return self.get_prompt_template(workspace_id, template_id)

    def rollback_prompt_version(self, *, workspace_id: str, template_id: str, version_number: int):
        t = self.prompt_templates.get(template_id)
        if not t or t["workspace_id"] != workspace_id:
            return None
        if not any(v["version_number"] == int(version_number) for v in t["versions"]):
            return None
        t["active_version"] = int(version_number)
        t["updated_at"] = datetime.now(timezone.utc).isoformat()
        return self.get_prompt_template(workspace_id, template_id)

    def delete_prompt_template(self, *, workspace_id: str, template_id: str) -> bool:
        t = self.prompt_templates.get(template_id)
        if not t or t["workspace_id"] != workspace_id:
            return False
        del self.prompt_templates[template_id]
        return True

    def get_workspace_security_policy(self, workspace_id: str):
        ws = self.workspaces.get(workspace_id) or {}
        return dict(ws.get("security_policy") or {})

    def update_workspace_security_policy(self, workspace_id: str, policy: dict):
        if workspace_id in self.workspaces:
            self.workspaces[workspace_id]["security_policy"] = dict(policy)
        return dict(policy)

    def get_security_violation_analytics(self, workspace_id: str, limit: int = 20):
        tids = self._ws_tids(workspace_id) or set()
        evs = [e for e in self.guardrail_events if e.get("tenant_id") in tids]
        counts = {}
        for e in evs:
            key = (e.get("rule_name", "unknown"), e.get("severity", "high"))
            counts[key] = counts.get(key, 0) + 1
        by_rule = [{"rule_name": k[0], "severity": k[1], "count": v} for k, v in sorted(counts.items(), key=lambda kv: -kv[1])[:limit]]
        return {
            "workspace_id": workspace_id,
            "total_events": len(evs),
            "blocked_events": sum(1 for e in evs if e.get("blocked")),
            "redacted_events": sum(1 for e in evs if not e.get("blocked")),
            "by_rule": by_rule,
        }

    def save_request_trace(self, request_id: str, trace_id: str, trace_spans: list[dict]) -> None:
        for r in self.requests:
            if r.get("request_id") == request_id:
                r["trace_id"] = trace_id
                r["trace_spans"] = list(trace_spans)

    def get_request_trace(self, workspace_id: str, request_id: str):
        tids = self._ws_tids(workspace_id) or set()
        for r in self.requests:
            if r.get("request_id") == request_id and r.get("tenant_id") in tids:
                return {**r, "attempts": [a for a in getattr(self, "attempts", []) if a.get("request_id") == request_id]}
        return None

    def get_observability_overview(self, workspace_id: str, window_hours: int = 24):
        tids = self._ws_tids(workspace_id) or set()
        reqs = [r for r in self.requests if r.get("tenant_id") in tids]
        hits = sum(1 for r in reqs if r.get("cache_hit"))
        return {
            "workspace_id": workspace_id,
            "window_hours": window_hours,
            "total_requests": len(reqs),
            "cache_hits": hits,
            "cache_misses": max(0, len(reqs) - hits),
            "fallback_requests": sum(1 for r in reqs if r.get("fallback_triggered")),
            "provider_availability": [],
            "error_classification": [],
        }

    def list_eval_datasets(self, workspace_id: str):
        return [dict(d) for d in self.eval_datasets.values() if d["workspace_id"] == workspace_id]

    def get_eval_dataset(self, workspace_id: str, dataset_id: str):
        d = self.eval_datasets.get(dataset_id)
        return dict(d) if d and d["workspace_id"] == workspace_id else None

    def create_eval_dataset(self, *, workspace_id: str, name: str, description: str = "", cases: list[dict], created_by=None):
        did = str(uuid.uuid4())
        row = {
            "id": did,
            "workspace_id": workspace_id,
            "name": name.strip(),
            "description": description.strip(),
            "cases": list(cases),
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self.eval_datasets[did] = row
        return dict(row)

    def delete_eval_dataset(self, workspace_id: str, dataset_id: str) -> bool:
        d = self.eval_datasets.get(dataset_id)
        if not d or d["workspace_id"] != workspace_id:
            return False
        del self.eval_datasets[dataset_id]
        return True

    def create_eval_run(self, *, workspace_id: str, dataset_id: str, models: list[str], prompt_template_id=None, prompt_version=None, baseline_run_id=None, regression_detected: bool = False, report: dict = None, created_by=None):
        rid = str(uuid.uuid4())
        row = {
            "id": rid,
            "workspace_id": workspace_id,
            "dataset_id": dataset_id,
            "models": list(models),
            "prompt_template_id": prompt_template_id,
            "prompt_version": prompt_version,
            "baseline_run_id": baseline_run_id,
            "regression_detected": bool(regression_detected),
            "report": report or {},
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self.eval_runs[rid] = row
        return dict(row)

    def list_eval_runs(self, workspace_id: str, limit: int = 20):
        return [dict(r) for r in reversed(list(self.eval_runs.values())) if r["workspace_id"] == workspace_id][:limit]

    def get_eval_run(self, workspace_id: str, run_id: str):
        r = self.eval_runs.get(run_id)
        return dict(r) if r and r["workspace_id"] == workspace_id else None

    def list_user_sessions(self, user_id: str):
        from time import time as _t
        return [
            dict(s) for s in self.user_sessions.values()
            if s["user_id"] == user_id and s["revoked_at"] is None and s["expires_at"] > _t()
        ]

    def revoke_user_session(self, user_id: str, session_id: str) -> bool:
        from time import time as _t
        s = self.user_sessions.get(session_id)
        if not s or s["user_id"] != user_id or s["revoked_at"] is not None:
            return False
        s["revoked_at"] = _t()
        self.revoked_tokens.add(s["token_jti"])
        return True

    def revoke_other_user_sessions(self, user_id: str, keep_jti: str) -> int:
        from time import time as _t
        count = 0
        for s in self.user_sessions.values():
            if s["user_id"] == user_id and s["token_jti"] != keep_jti and s["revoked_at"] is None:
                s["revoked_at"] = _t()
                self.revoked_tokens.add(s["token_jti"])
                count += 1
        return count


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

