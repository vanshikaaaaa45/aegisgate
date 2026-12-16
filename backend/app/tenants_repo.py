"""PostgreSQL repository for AegisGate tenants, requests, guardrails, and analytics."""

from __future__ import annotations

import hashlib
import json as _json
import re
import secrets
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Optional
from uuid import UUID

from app.db import get_db_conn


def _slugify(name: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "workspace"
    return f"{base[:40]}-{secrets.token_hex(3)}"


def hash_api_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.strip().encode("utf-8")).hexdigest()


def generate_api_key() -> tuple[str, str, str]:
    raw = f"ag_live_{secrets.token_hex(20)}"
    return raw, hash_api_key(raw), raw[:16] + "..."


def _json_safe(val: Any) -> Any:
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, UUID):
        return str(val)
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, dict):
        return {str(k): _json_safe(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_json_safe(v) for v in val]
    return val


class TenantRepository:
    """Data access layer for multi-tenant LLM gateway keys and telemetry ledger."""

    def __init__(self, conn_factory: Callable[..., Any] = get_db_conn) -> None:
        self._conn_factory = conn_factory

    def create_user_and_workspace(
        self,
        *,
        email: str,
        full_name: str,
        password_hash: str,
        workspace_name: str,
    ) -> dict[str, Any]:
        clean_email = email.strip().lower()
        clean_ws = (workspace_name or f"{clean_email.split('@')[0]}'s Workspace").strip()
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO users (email, full_name, password_hash)
                    VALUES (%s, %s, %s)
                    RETURNING id, email, full_name, is_active, created_at
                    """,
                    (clean_email, full_name.strip(), password_hash),
                )
                user = _json_safe(dict(cur.fetchone()))

                cur.execute(
                    """
                    INSERT INTO workspaces (name, slug, owner_user_id)
                    VALUES (%s, %s, %s)
                    RETURNING id, name, slug, owner_user_id, created_at
                    """,
                    (clean_ws, _slugify(clean_ws), user["id"]),
                )
                ws = _json_safe(dict(cur.fetchone()))

                cur.execute(
                    """
                    INSERT INTO workspace_memberships (workspace_id, user_id, role)
                    VALUES (%s, %s, 'owner')
                    """,
                    (ws["id"], user["id"]),
                )
            conn.commit()
        return {"user": user, "workspace": ws, "role": "owner"}

    def get_user_by_email(self, email: str) -> Optional[dict[str, Any]]:
        clean = email.strip().lower()
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM users WHERE email = %s LIMIT 1", (clean,))
                row = cur.fetchone()
        return _json_safe(dict(row)) if row else None

    def list_user_workspaces(self, user_id: str) -> list[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT w.id, w.name, w.slug, m.role, w.created_at
                    FROM workspace_memberships m
                    JOIN workspaces w ON w.id = m.workspace_id
                    WHERE m.user_id = %s
                    ORDER BY w.created_at ASC
                    """,
                    (user_id,),
                )
                rows = cur.fetchall()
        return [_json_safe(dict(r)) for r in rows]

    def get_workspace_membership(self, *, user_id: str, workspace_id: str) -> Optional[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT m.workspace_id, m.user_id, m.role,
                           u.email, u.full_name, u.is_active AS user_active,
                           w.name AS workspace_name
                    FROM workspace_memberships m
                    JOIN users u ON u.id = m.user_id
                    JOIN workspaces w ON w.id = m.workspace_id
                    WHERE m.user_id = %s AND m.workspace_id = %s
                    LIMIT 1
                    """,
                    (user_id, workspace_id),
                )
                row = cur.fetchone()
        return _json_safe(dict(row)) if row else None

    def list_workspace_members(self, workspace_id: str) -> list[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT m.user_id, u.email, u.full_name, m.role, u.is_active, m.created_at
                    FROM workspace_memberships m
                    JOIN users u ON u.id = m.user_id
                    WHERE m.workspace_id = %s
                    ORDER BY m.created_at ASC
                    """,
                    (workspace_id,),
                )
                rows = cur.fetchall()
        return [_json_safe(dict(r)) for r in rows]

    def add_workspace_member(self, *, workspace_id: str, user_id: str, role: str) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM workspaces WHERE id = %s FOR UPDATE", (workspace_id,))
                cur.execute(
                    "SELECT role FROM workspace_memberships WHERE workspace_id = %s AND user_id = %s FOR UPDATE",
                    (workspace_id, user_id),
                )
                existing = cur.fetchone()
                if existing and existing["role"] == "owner" and role != "owner":
                    cur.execute(
                        "SELECT COUNT(*) AS cnt FROM workspace_memberships WHERE workspace_id = %s AND role = 'owner'",
                        (workspace_id,),
                    )
                    if int((cur.fetchone() or {}).get("cnt") or 0) <= 1:
                        conn.rollback()
                        raise ValueError("Cannot demote the last owner of the workspace")
                cur.execute(
                    """
                    INSERT INTO workspace_memberships (workspace_id, user_id, role)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (workspace_id, user_id)
                    DO UPDATE SET role = EXCLUDED.role
                    RETURNING workspace_id, user_id, role, created_at
                    """,
                    (workspace_id, user_id, role),
                )
                row = _json_safe(dict(cur.fetchone()))
            conn.commit()
        return row

    # ── Account Security (Email Verification, Password Reset, TOTP MFA, Sessions) ──

    # ── FinOps Intelligence (Forecasting, Anomalies, Model Comparison, Reconciliation) ──

    # ── Prompt Management (CRUD, Versioning, Rollback, Environments) ──

    # ── Milestone 5: Workspace Security Policy & Violation Analytics ──

    def record_admin_audit(
        self,
        *,
        workspace_id: str,
        actor_user_id: Optional[str],
        actor_email: str,
        action: str,
        resource_type: str,
        resource_id: str = "",
        details: Optional[dict[str, Any]] = None,
    ) -> None:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO admin_audit_logs (
                        workspace_id, actor_user_id, actor_email, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb)
                    """,
                    (
                        workspace_id,
                        actor_user_id,
                        actor_email,
                        action,
                        resource_type,
                        str(resource_id),
                        _json.dumps(_json_safe(details or {})),
                    ),
                )
            conn.commit()

    def list_admin_audit_logs(self, workspace_id: str, limit: int = 50) -> list[dict[str, Any]]:
        row_limit = max(1, min(int(limit), 200))
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, workspace_id, actor_user_id, actor_email, action,
                           resource_type, resource_id, details, created_at
                    FROM admin_audit_logs
                    WHERE workspace_id = %s
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (workspace_id, row_limit),
                )
                rows = cur.fetchall()
        return [_json_safe(dict(r)) for r in rows]

    def create_tenant(
        self,
        *,
        name: str,
        workspace_id: Optional[str] = None,
        created_by: Optional[str] = None,
        rpm_limit: int = 60,
        daily_budget_usd: float = 10.0,
        primary_model: str = "openai/gpt-oss-120b",
        fallback_model: str = "openai/gpt-oss-20b",
        fallback_chain: Optional[list[str]] = None,
        routing_mode: str = "auto",
        routing_weights: Optional[dict[str, float]] = None,
        routing_rules: Optional[dict[str, str]] = None,
        cache_threshold: float = 0.90,
    ) -> dict[str, Any]:
        raw_key, key_hash, key_prefix = generate_api_key()
        chain_json = _json.dumps(list(fallback_chain) if fallback_chain else [])
        weights_json = _json.dumps(_json_safe(routing_weights or {}))
        rules_json = _json.dumps(_json_safe(routing_rules or {}))
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO tenants (
                        workspace_id, name, api_key_hash, key_prefix, rpm_limit, daily_budget_usd,
                        primary_model, fallback_model, fallback_chain, routing_mode,
                        routing_weights, routing_rules, cache_threshold
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s::jsonb, %s::jsonb, %s)
                    RETURNING id, workspace_id, name, key_prefix, rpm_limit, daily_budget_usd,
                              primary_model, fallback_model, fallback_chain, routing_mode,
                              routing_weights, routing_rules, cache_threshold, is_active, created_at
                    """,
                    (
                        workspace_id,
                        name.strip(),
                        key_hash,
                        key_prefix,
                        rpm_limit,
                        daily_budget_usd,
                        primary_model,
                        fallback_model,
                        chain_json,
                        routing_mode,
                        weights_json,
                        rules_json,
                        cache_threshold,
                    ),
                )
                row = _json_safe(dict(cur.fetchone()))
                if workspace_id:
                    cur.execute(
                        """
                        INSERT INTO api_keys (
                            workspace_id, tenant_id, name, key_hash, key_prefix, scopes, created_by
                        )
                        VALUES (%s, %s, %s, %s, %s, '["chat:completions"]'::jsonb, %s)
                        """,
                        (workspace_id, row["id"], f"{name.strip()}-default", key_hash, key_prefix, created_by),
                    )
            conn.commit()
        return {"tenant": row, "raw_api_key": raw_key}

    def authenticate_key(self, raw_key: str) -> Optional[dict[str, Any]]:
        if not raw_key:
            return None
        key_hash = hash_api_key(raw_key)
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT t.id, t.workspace_id, t.name, k.key_prefix, t.rpm_limit,
                           t.daily_budget_usd, t.primary_model, t.fallback_model, t.fallback_chain,
                           t.routing_mode, t.routing_weights, t.routing_rules,
                           t.cache_threshold, t.guardrail_policy, t.is_active,
                           k.id AS api_key_id, k.scopes AS key_scopes,
                           k.is_active AS key_is_active, k.expires_at AS key_expires_at
                    FROM api_keys k
                    JOIN tenants t ON t.id = k.tenant_id
                    WHERE k.key_hash = %s
                    LIMIT 1
                    """,
                    (key_hash,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                if not row["key_is_active"] or not row["is_active"]:
                    return None
                if row["key_expires_at"] is not None and row["key_expires_at"] <= datetime.now(row["key_expires_at"].tzinfo):
                    return None
                cur.execute("UPDATE api_keys SET last_used_at = NOW() WHERE id = %s", (row["api_key_id"],))
                conn.commit()
                return _json_safe(dict(row))

    def list_tenants(self, workspace_id: Optional[str] = None) -> list[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                if workspace_id:
                    cur.execute(
                        """
                        SELECT id, workspace_id, name, key_prefix, rpm_limit, daily_budget_usd,
                               primary_model, fallback_model, fallback_chain, routing_mode,
                               cache_threshold, is_active, created_at
                        FROM tenants
                        WHERE workspace_id = %s
                        ORDER BY created_at DESC
                        """,
                        (workspace_id,),
                    )
                else:
                    cur.execute(
                        """
                        SELECT id, workspace_id, name, key_prefix, rpm_limit, daily_budget_usd,
                               primary_model, fallback_model, fallback_chain, routing_mode,
                               cache_threshold, is_active, created_at
                        FROM tenants
                        ORDER BY created_at DESC
                        """
                    )
                rows = cur.fetchall()
        return [_json_safe(dict(r)) for r in rows]

    def get_tenant(self, tenant_id: str, workspace_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                if workspace_id:
                    cur.execute(
                        "SELECT * FROM tenants WHERE id = %s AND workspace_id = %s LIMIT 1",
                        (tenant_id, workspace_id),
                    )
                else:
                    cur.execute("SELECT * FROM tenants WHERE id = %s LIMIT 1", (tenant_id,))
                row = cur.fetchone()
        return _json_safe(dict(row)) if row else None

    def create_api_key(
        self,
        *,
        workspace_id: str,
        tenant_id: str,
        name: str,
        scopes: Optional[list[str]] = None,
        expires_at: Optional[datetime] = None,
        created_by: Optional[str] = None,
    ) -> dict[str, Any]:
        raw_key, key_hash, key_prefix = generate_api_key()
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO api_keys (
                        workspace_id, tenant_id, name, key_hash, key_prefix,
                        scopes, expires_at, created_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                    RETURNING id, workspace_id, tenant_id, name, key_prefix, scopes,
                              is_active, expires_at, last_used_at, created_at
                    """,
                    (
                        workspace_id,
                        tenant_id,
                        name.strip(),
                        key_hash,
                        key_prefix,
                        _json.dumps(scopes or ["chat:completions"]),
                        expires_at,
                        created_by,
                    ),
                )
                row = _json_safe(dict(cur.fetchone()))
            conn.commit()
        return {"api_key": row, "raw_api_key": raw_key}

    def list_api_keys(self, workspace_id: str) -> list[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT k.id, k.workspace_id, k.tenant_id, t.name AS tenant_name,
                           k.name, k.key_prefix, k.scopes, k.is_active,
                           k.expires_at, k.last_used_at, k.created_at, k.revoked_at
                    FROM api_keys k
                    JOIN tenants t ON t.id = k.tenant_id
                    WHERE k.workspace_id = %s
                    ORDER BY k.created_at DESC
                    """,
                    (workspace_id,),
                )
                rows = cur.fetchall()
        return [_json_safe(dict(r)) for r in rows]

    def rotate_api_key(self, key_id: str, workspace_id: str, created_by: Optional[str] = None) -> Optional[dict[str, Any]]:
        raw_key, key_hash, key_prefix = generate_api_key()
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE api_keys
                    SET is_active = FALSE, revoked_at = NOW()
                    WHERE id = %s AND workspace_id = %s AND is_active = TRUE
                    RETURNING tenant_id, name, scopes, expires_at
                    """,
                    (key_id, workspace_id),
                )
                old = cur.fetchone()
                if not old:
                    conn.rollback()
                    return None
                cur.execute(
                    """
                    INSERT INTO api_keys (
                        workspace_id, tenant_id, name, key_hash, key_prefix,
                        scopes, expires_at, created_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                    RETURNING id, workspace_id, tenant_id, name, key_prefix, scopes,
                              is_active, expires_at, last_used_at, created_at
                    """,
                    (
                        workspace_id,
                        old["tenant_id"],
                        old["name"],
                        key_hash,
                        key_prefix,
                        _json.dumps(old["scopes"]),
                        old["expires_at"],
                        created_by,
                    ),
                )
                new_row = _json_safe(dict(cur.fetchone()))
            conn.commit()
        return {"api_key": new_row, "raw_api_key": raw_key}

    def revoke_api_key(self, key_id: str, workspace_id: str) -> bool:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE api_keys
                    SET is_active = FALSE, revoked_at = NOW()
                    WHERE id = %s AND workspace_id = %s
                    RETURNING id
                    """,
                    (key_id, workspace_id),
                )
                row = cur.fetchone()
            conn.commit()
        return row

    # ── Account Security (Email Verification, Password Reset, TOTP MFA, Sessions) ──

    # ── FinOps Intelligence (Forecasting, Anomalies, Model Comparison, Reconciliation) ──

    # ── Prompt Management (CRUD, Versioning, Rollback, Environments) ──

    # ── Milestone 5: Workspace Security Policy & Violation Analytics ──

    def update_tenant_policy(
        self,
        tenant_id: str,
        *,
        workspace_id: Optional[str] = None,
        rpm_limit: Optional[int] = None,
        daily_budget_usd: Optional[float] = None,
        primary_model: Optional[str] = None,
        fallback_model: Optional[str] = None,
        fallback_chain: Optional[list[str]] = None,
        routing_mode: Optional[str] = None,
        routing_weights: Optional[dict[str, float]] = None,
        routing_rules: Optional[dict[str, str]] = None,
        cache_threshold: Optional[float] = None,
        guardrail_policy: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        ws_filter = "AND workspace_id = %s" if workspace_id else ""
        gp_json = _json.dumps(_json_safe(guardrail_policy)) if guardrail_policy is not None else None
        chain_json = _json.dumps(list(fallback_chain)) if fallback_chain is not None else None
        weights_json = _json.dumps(_json_safe(routing_weights)) if routing_weights is not None else None
        rules_json = _json.dumps(_json_safe(routing_rules)) if routing_rules is not None else None
        params: list[Any] = [rpm_limit, daily_budget_usd, primary_model, fallback_model, chain_json, routing_mode, weights_json, rules_json, cache_threshold, gp_json, tenant_id]
        if workspace_id:
            params.append(workspace_id)
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE tenants
                    SET rpm_limit = COALESCE(%s, rpm_limit),
                        daily_budget_usd = COALESCE(%s, daily_budget_usd),
                        primary_model = COALESCE(%s, primary_model),
                        fallback_model = COALESCE(%s, fallback_model),
                        fallback_chain = COALESCE(%s::jsonb, fallback_chain),
                        routing_mode = COALESCE(%s, routing_mode),
                        routing_weights = COALESCE(%s::jsonb, routing_weights),
                        routing_rules = COALESCE(%s::jsonb, routing_rules),
                        cache_threshold = COALESCE(%s, cache_threshold),
                        guardrail_policy = COALESCE(%s::jsonb, guardrail_policy),
                        updated_at = NOW()
                    WHERE id = %s {ws_filter}
                    RETURNING id, workspace_id, name, key_prefix, rpm_limit, daily_budget_usd,
                              primary_model, fallback_model, fallback_chain, routing_mode,
                              routing_weights, routing_rules, cache_threshold, guardrail_policy, is_active, updated_at
                    """,
                    tuple(params),
                )
                row = cur.fetchone()
            conn.commit()
        return _json_safe(dict(row)) if row else None

    def reserve_daily_budget(self, tenant_id: str, estimated_usd: float) -> Optional[str]:
        """Atomically reserve estimated spend against tenant daily_budget_usd using row locking."""
        est = max(0.0, float(estimated_usd))
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT daily_budget_usd FROM tenants WHERE id = %s FOR UPDATE",
                    (tenant_id,),
                )
                trow = cur.fetchone()
                if not trow:
                    conn.rollback()
                    return None
                budget = float(trow["daily_budget_usd"] or 0.0)
                # One statement = one snapshot. With two statements, a request finishing in
                # between would be counted in neither spend nor reservations.
                cur.execute(
                    """
                    SELECT
                      (SELECT COALESCE(SUM(cost_usd), 0) FROM gateway_requests
                        WHERE tenant_id = %s AND created_at >= date_trunc('day', NOW())) AS spend,
                      (SELECT COALESCE(SUM(reserved_usd), 0) FROM budget_reservations
                        WHERE tenant_id = %s AND status = 'reserved' AND expires_at > NOW()) AS reserved
                    """,
                    (tenant_id, tenant_id),
                )
                usage = cur.fetchone()
                committed = float(usage["spend"]) + float(usage["reserved"])
                if committed >= budget or committed + est > budget:
                    conn.rollback()
                    return None
                cur.execute(
                    """
                    INSERT INTO budget_reservations (tenant_id, reserved_usd, status)
                    VALUES (%s, %s, 'reserved')
                    RETURNING id
                    """,
                    (tenant_id, est),
                )
                res_id = str(cur.fetchone()["id"])
            conn.commit()
        return res_id

    def extend_budget_reservation(self, reservation_id: Optional[str]) -> None:
        if not reservation_id:
            return
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE budget_reservations
                    SET expires_at = NOW() + INTERVAL '15 minutes'
                    WHERE id = %s AND status = 'reserved'
                    """,
                    (reservation_id,),
                )
            conn.commit()

    def reconcile_budget_reservation(self, reservation_id: Optional[str]) -> None:
        if not reservation_id:
            return
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE budget_reservations SET status = 'reconciled' WHERE id = %s AND status = 'reserved'",
                    (reservation_id,),
                )
            conn.commit()

    def release_budget_reservation(self, reservation_id: Optional[str]) -> None:
        if not reservation_id:
            return
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE budget_reservations SET status = 'released' WHERE id = %s AND status = 'reserved'",
                    (reservation_id,),
                )
            conn.commit()

    def get_daily_spend(self, tenant_id: str) -> float:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COALESCE(SUM(cost_usd), 0.0) AS spend
                    FROM gateway_requests
                    WHERE tenant_id = %s
                      AND created_at >= date_trunc('day', NOW())
                    """,
                    (tenant_id,),
                )
                row = cur.fetchone()
        return float(row["spend"]) if row else 0.0

    def get_workspace_retention(self, workspace_id: str) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT retention_enabled, retention_days FROM workspaces WHERE id = %s",
                    (workspace_id,),
                )
                row = cur.fetchone()
        if not row:
            return {"retention_enabled": False, "retention_days": 30}
        return {"retention_enabled": bool(row["retention_enabled"]), "retention_days": int(row["retention_days"])}

    def update_workspace_retention(
        self, workspace_id: str, *, retention_enabled: bool, retention_days: int
    ) -> dict[str, Any]:
        days = max(1, min(int(retention_days), 3650))
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE workspaces
                    SET retention_enabled = %s, retention_days = %s
                    WHERE id = %s
                    RETURNING retention_enabled, retention_days
                    """,
                    (bool(retention_enabled), days, workspace_id),
                )
                row = cur.fetchone()
            conn.commit()
        if not row:
            return {"retention_enabled": bool(retention_enabled), "retention_days": days}
        return {"retention_enabled": bool(row["retention_enabled"]), "retention_days": int(row["retention_days"])}

    def run_retention_cleanup(self) -> dict[str, Any]:
        """Advisory-locked cleanup for workspaces with retention_enabled=TRUE.

        Nulls prompt_preview & error_message on old gateway_requests (preserving cost/token rows
        and never touching today's rows), deletes old guardrail_events, expired non-active
        budget_reservations, and expired revoked_tokens.
        """
        summary = {"acquired_lock": False, "workspaces_cleaned": 0, "scrubbed_requests": 0, "deleted_guardrail_events": 0, "deleted_reservations": 0, "deleted_revoked_tokens": 0}
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT pg_try_advisory_lock(84729104) AS locked")
                if not cur.fetchone()["locked"]:
                    conn.rollback()
                    return summary
                summary["acquired_lock"] = True
                try:
                    cur.execute(
                        "SELECT id, retention_days FROM workspaces WHERE retention_enabled = TRUE"
                    )
                    workspaces = cur.fetchall()
                    for ws in workspaces:
                        ws_id = str(ws["id"])
                        days = max(1, int(ws["retention_days"] or 30))
                        cur.execute(
                            """
                            UPDATE gateway_requests g
                            SET prompt_preview = '', error_message = ''
                            FROM tenants t
                            WHERE t.id = g.tenant_id AND t.workspace_id = %s
                              AND g.created_at < LEAST(NOW() - (%s * INTERVAL '1 day'), date_trunc('day', NOW()))
                              AND (COALESCE(g.prompt_preview, '') <> '' OR COALESCE(g.error_message, '') <> '')
                            """,
                            (ws_id, days),
                        )
                        scrubbed = int(cur.rowcount)
                        cur.execute(
                            """
                            DELETE FROM guardrail_events e
                            USING tenants t
                            WHERE t.id = e.tenant_id AND t.workspace_id = %s
                              AND e.created_at < LEAST(NOW() - (%s * INTERVAL '1 day'), date_trunc('day', NOW()))
                            """,
                            (ws_id, days),
                        )
                        del_ev = int(cur.rowcount)
                        cur.execute(
                            """
                            DELETE FROM budget_reservations r
                            USING tenants t
                            WHERE t.id = r.tenant_id AND t.workspace_id = %s
                              AND r.status <> 'reserved'
                              AND r.expires_at < LEAST(NOW() - (%s * INTERVAL '1 day'), date_trunc('day', NOW()))
                            """,
                            (ws_id, days),
                        )
                        del_res = int(cur.rowcount)
                        summary["workspaces_cleaned"] += 1
                        summary["scrubbed_requests"] += scrubbed
                        summary["deleted_guardrail_events"] += del_ev
                        summary["deleted_reservations"] += del_res
                        if scrubbed or del_ev or del_res:
                            cur.execute(
                                """
                                INSERT INTO admin_audit_logs (
                                    workspace_id, actor_user_id, actor_email, action,
                                    resource_type, resource_id, details
                                )
                                VALUES (%s, NULL, 'system@aegisgate', 'privacy.retention_cleanup', 'workspace', %s, %s::jsonb)
                                """,
                                (ws_id, ws_id, _json.dumps({"retention_days": days, "scrubbed_requests": scrubbed, "deleted_guardrail_events": del_ev, "deleted_reservations": del_res})),
                            )
                    cur.execute("DELETE FROM revoked_tokens WHERE expires_at < NOW()")
                    summary["deleted_revoked_tokens"] = int(cur.rowcount)
                    conn.commit()
                finally:
                    cur.execute("SELECT pg_advisory_unlock(84729104)")
                    conn.commit()
        return summary

    def purge_workspace_logs(self, *, workspace_id: str, retention_days: int = 30, scrub_previews_only: bool = False) -> dict[str, int]:
        days = max(0, int(retention_days))
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                if scrub_previews_only:
                    cur.execute(
                        """
                        UPDATE gateway_requests g
                        SET prompt_preview = ''
                        FROM tenants t
                        WHERE t.id = g.tenant_id AND t.workspace_id = %s
                          AND g.created_at < NOW() - (%s * INTERVAL '1 day')
                        """,
                        (workspace_id, days),
                    )
                    scrubbed = cur.rowcount
                    conn.commit()
                    return {"scrubbed_requests": int(scrubbed), "deleted_requests": 0, "deleted_guardrail_events": 0}
                cur.execute(
                    """
                    DELETE FROM gateway_requests g
                    USING tenants t
                    WHERE t.id = g.tenant_id AND t.workspace_id = %s
                      AND g.created_at < LEAST(NOW() - (%s * INTERVAL '1 day'), date_trunc('day', NOW()))
                    """,
                    (workspace_id, days),
                )
                del_req = cur.rowcount
                cur.execute(
                    """
                    DELETE FROM guardrail_events e
                    USING tenants t
                    WHERE t.id = e.tenant_id AND t.workspace_id = %s
                      AND e.created_at < NOW() - (%s * INTERVAL '1 day')
                    """,
                    (workspace_id, days),
                )
                del_ev = cur.rowcount
            conn.commit()
        return {"scrubbed_requests": 0, "deleted_requests": int(del_req), "deleted_guardrail_events": int(del_ev)}

    def delete_tenant(self, tenant_id: str, workspace_id: Optional[str] = None) -> bool:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                if workspace_id:
                    cur.execute("DELETE FROM tenants WHERE id = %s AND workspace_id = %s RETURNING id", (tenant_id, workspace_id))
                else:
                    cur.execute("DELETE FROM tenants WHERE id = %s RETURNING id", (tenant_id,))
                row = cur.fetchone()
            conn.commit()
        return row

    # ── Account Security (Email Verification, Password Reset, TOTP MFA, Sessions) ──

    # ── Account Security (Email Verification, Password Reset, TOTP MFA, Sessions) ──

    # ── FinOps Intelligence (Forecasting, Anomalies, Model Comparison, Reconciliation) ──

    # ── Prompt Management (CRUD, Versioning, Rollback, Environments) ──

    # ── Milestone 5: Workspace Security Policy & Violation Analytics ──

    # ── FinOps Intelligence (Forecasting, Anomalies, Model Comparison, Reconciliation) ──

    # ── Prompt Management (CRUD, Versioning, Rollback, Environments) ──

    # ── Milestone 5: Workspace Security Policy & Violation Analytics ──

    def record_request(
        self,
        *,
        tenant_id: str,
        model_requested: str,
        model_used: str,
        provider: str,
        cache_hit: bool,
        guardrail_status: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        latency_ms: float,
        status: str,
        error_message: Optional[str] = None,
        prompt_preview: str = "",
        usage_estimated: bool = False,
        request_id: Optional[str] = None,
        lifecycle_state: str = "completed",
        routing_reason: str = "",
        fallback_reason: str = "",
        estimated_cost_usd: Optional[float] = None,
        cost_source: str = "estimated",
        pricing_version: str = "2026-12-v1",
        price_known: bool = True,
        possible_duplicate: bool = False,
    ) -> None:
        est = float(estimated_cost_usd if estimated_cost_usd is not None else cost_usd)
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO gateway_requests (
                        tenant_id, model_requested, model_used, provider,
                        cache_hit, guardrail_status, prompt_tokens,
                        completion_tokens, cost_usd, latency_ms, status,
                        error_message, prompt_preview, usage_estimated,
                        request_id, lifecycle_state, routing_reason, fallback_reason,
                        estimated_cost_usd, cost_source, pricing_version, price_known, possible_duplicate
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        tenant_id,
                        model_requested,
                        model_used,
                        provider,
                        cache_hit,
                        guardrail_status,
                        prompt_tokens,
                        completion_tokens,
                        cost_usd,
                        latency_ms,
                        status,
                        error_message,
                        prompt_preview[:200],
                        bool(usage_estimated),
                        request_id,
                        lifecycle_state,
                        routing_reason[:255],
                        fallback_reason[:255],
                        est,
                        cost_source,
                        pricing_version,
                        bool(price_known),
                        bool(possible_duplicate),
                    ),
                )
            conn.commit()

    def create_gateway_request(
        self,
        *,
        request_id: str,
        tenant_id: str,
        model_requested: str,
        guardrail_status: str,
        prompt_preview: str,
        routing_reason: str,
        estimated_cost_usd: float,
        pricing_version: str,
        price_known: bool,
        reservation_id: Optional[str],
    ) -> None:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO gateway_requests (
                        request_id, tenant_id, model_requested, model_used, provider,
                        cache_hit, guardrail_status, prompt_tokens, completion_tokens,
                        cost_usd, latency_ms, status, prompt_preview,
                        lifecycle_state, routing_reason, estimated_cost_usd,
                        cost_source, pricing_version, price_known, reservation_id
                    )
                    VALUES (%s, %s, %s, 'pending', 'pending', FALSE, %s, 0, 0, 0.0, 0.0, 'reserved', %s,
                            'reserved', %s, %s, 'estimated', %s, %s, %s)
                    """,
                    (
                        request_id,
                        tenant_id,
                        model_requested,
                        guardrail_status,
                        prompt_preview[:200],
                        routing_reason[:255],
                        float(estimated_cost_usd),
                        pricing_version,
                        bool(price_known),
                        reservation_id,
                    ),
                )
            conn.commit()

    def mark_request_submitted(self, request_id: str) -> bool:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE gateway_requests
                    SET lifecycle_state = 'submitted', status = 'submitted', updated_at = NOW()
                    WHERE request_id = %s AND lifecycle_state = 'reserved'
                    """,
                    (request_id,),
                )
                updated = cur.rowcount == 1
            conn.commit()
        return updated

    def finalize_gateway_request(
        self,
        *,
        request_id: str,
        lifecycle_state: str,
        model_used: str,
        provider: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        cost_source: str,
        pricing_version: str,
        price_known: bool,
        possible_duplicate: bool,
        fallback_reason: str,
        latency_ms: float,
        status: str,
        error_message: Optional[str],
        usage_estimated: bool,
    ) -> bool:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE gateway_requests
                    SET lifecycle_state = %s,
                        model_used = %s,
                        provider = %s,
                        prompt_tokens = %s,
                        completion_tokens = %s,
                        cost_usd = %s,
                        cost_source = %s,
                        pricing_version = %s,
                        price_known = %s,
                        possible_duplicate = %s,
                        fallback_reason = %s,
                        latency_ms = %s,
                        status = %s,
                        error_message = %s,
                        usage_estimated = %s,
                        updated_at = NOW()
                    WHERE request_id = %s AND lifecycle_state IN ('reserved', 'submitted')
                    """,
                    (
                        lifecycle_state,
                        model_used,
                        provider,
                        prompt_tokens,
                        completion_tokens,
                        float(cost_usd),
                        cost_source,
                        pricing_version,
                        bool(price_known),
                        bool(possible_duplicate),
                        fallback_reason[:255],
                        float(latency_ms),
                        status,
                        error_message,
                        bool(usage_estimated),
                        request_id,
                    ),
                )
                updated = cur.rowcount == 1
            conn.commit()
        return updated

    def record_gateway_attempts(
        self, request_id: str, tenant_id: str, attempts: list[dict[str, Any]]
    ) -> None:
        if not attempts:
            return
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                for a in attempts:
                    cur.execute(
                        """
                        INSERT INTO gateway_attempts (
                            request_id, tenant_id, attempt_number, provider, model,
                            outcome, error_class, error_message, latency_ms
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            request_id,
                            tenant_id,
                            int(a.get("attempt_number") or 0),
                            str(a.get("provider") or "unknown")[:40],
                            str(a.get("model") or "unknown")[:120],
                            str(a.get("outcome") or "unknown")[:40],
                            str(a.get("error_class") or "")[:64],
                            str(a.get("error_message") or "")[:500],
                            float(a.get("latency_ms") or 0.0),
                        ),
                    )
            conn.commit()

    def reconcile_stuck_requests(self, stale_seconds: int = 300) -> int:
        secs = max(1, int(stale_seconds))
        reconciled = 0
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, request_id, reservation_id, estimated_cost_usd
                    FROM gateway_requests
                    WHERE lifecycle_state = 'submitted'
                      AND updated_at < NOW() - (%s * INTERVAL '1 second')
                    FOR UPDATE SKIP LOCKED
                    """,
                    (secs,),
                )
                rows = cur.fetchall()
                for r in rows:
                    cur.execute(
                        """
                        UPDATE gateway_requests
                        SET lifecycle_state = 'reconciled',
                            status = 'unknown',
                            cost_usd = %s,
                            cost_source = 'estimated',
                            error_message = COALESCE(NULLIF(error_message, ''), 'Reconciled by sweeper after stale submitted state'),
                            updated_at = NOW()
                        WHERE id = %s AND lifecycle_state = 'submitted'
                        """,
                        (float(r.get("estimated_cost_usd") or 0.0), r["id"]),
                    )
                    if cur.rowcount == 1:
                        reconciled += 1
                        if r.get("reservation_id"):
                            cur.execute(
                                "UPDATE budget_reservations SET status = 'reconciled' WHERE id = %s AND status = 'reserved'",
                                (r["reservation_id"],),
                            )
            conn.commit()
        return reconciled

    def get_analytics_timeseries(
        self,
        tenant_id: Optional[str] = None,
        workspace_id: Optional[str] = None,
        window_hours: int = 24,
    ) -> dict[str, Any]:
        win_h = max(1, min(int(window_hours), 720))
        clauses = ["g.created_at >= NOW() - (%s * INTERVAL '1 hour')"]
        params_list: list[Any] = [win_h]
        if tenant_id:
            clauses.append("g.tenant_id = %s")
            params_list.append(tenant_id)
        if workspace_id:
            clauses.append("t.workspace_id = %s")
            params_list.append(workspace_id)
        where = f"WHERE {' AND '.join(clauses)}"
        params = tuple(params_list)
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total_requests,
                        COUNT(*) FILTER (WHERE g.status = 'success' AND NOT g.cache_hit) AS upstream_success,
                        COUNT(*) FILTER (WHERE g.cache_hit) AS cached_requests,
                        COUNT(*) FILTER (WHERE g.status = 'error') AS error_requests,
                        COUNT(*) FILTER (WHERE g.status = 'blocked') AS blocked_requests,
                        COALESCE(SUM(g.prompt_tokens), 0) AS total_prompt_tokens,
                        COALESCE(SUM(g.completion_tokens), 0) AS total_completion_tokens,
                        COALESCE(SUM(g.prompt_tokens + g.completion_tokens), 0) AS total_tokens,
                        COALESCE(ROUND(AVG(g.latency_ms) FILTER (WHERE g.latency_ms > 0)::numeric, 2), 0.0) AS avg_ms,
                        COALESCE(
                            percentile_cont(0.50) WITHIN GROUP (ORDER BY g.latency_ms)
                            FILTER (WHERE g.latency_ms > 0), 0.0
                        ) AS p50_ms,
                        COALESCE(
                            percentile_cont(0.95) WITHIN GROUP (ORDER BY g.latency_ms)
                            FILTER (WHERE g.latency_ms > 0), 0.0
                        ) AS p95_ms,
                        COALESCE(
                            percentile_cont(0.99) WITHIN GROUP (ORDER BY g.latency_ms)
                            FILTER (WHERE g.latency_ms > 0), 0.0
                        ) AS p99_ms
                    FROM gateway_requests g
                    JOIN tenants t ON t.id = g.tenant_id
                    {where}
                    """,
                    params,
                )
                agg = _json_safe(dict(cur.fetchone() or {}))

                cur.execute(
                    f"""
                    SELECT
                        to_char(date_trunc('minute', g.created_at), 'HH24:MI') AS bucket,
                        COUNT(*) AS requests,
                        COUNT(*) FILTER (WHERE g.cache_hit) AS cache_hits,
                        COALESCE(SUM(g.cost_usd), 0.0) AS cost_usd,
                        COALESCE(SUM(g.prompt_tokens + g.completion_tokens), 0) AS tokens,
                        COALESCE(ROUND(AVG(g.latency_ms)::numeric, 2), 0.0) AS avg_latency_ms,
                        COALESCE(percentile_cont(0.50) WITHIN GROUP (ORDER BY g.latency_ms), 0.0) AS p50_latency_ms,
                        COALESCE(percentile_cont(0.95) WITHIN GROUP (ORDER BY g.latency_ms), 0.0) AS p95_latency_ms,
                        COALESCE(percentile_cont(0.99) WITHIN GROUP (ORDER BY g.latency_ms), 0.0) AS p99_latency_ms
                    FROM gateway_requests g
                    JOIN tenants t ON t.id = g.tenant_id
                    {where}
                    GROUP BY date_trunc('minute', g.created_at)
                    ORDER BY date_trunc('minute', g.created_at) DESC
                    LIMIT 48
                    """,
                    params,
                )
                series = [_json_safe(dict(r)) for r in cur.fetchall()][::-1]  # newest 48, oldest first

                cur.execute(
                    f"""
                    SELECT g.provider, COUNT(*) AS requests,
                           COALESCE(SUM(g.prompt_tokens + g.completion_tokens), 0) AS tokens,
                           COALESCE(SUM(g.cost_usd), 0.0) AS cost_usd,
                           COUNT(*) FILTER (WHERE g.status IN ('error', 'blocked')) AS errors
                    FROM gateway_requests g
                    JOIN tenants t ON t.id = g.tenant_id
                    {where}
                    GROUP BY g.provider
                    ORDER BY requests DESC
                    """,
                    params,
                )
                by_provider = [_json_safe(dict(r)) for r in cur.fetchall()]

                cur.execute(
                    f"""
                    SELECT g.model_used AS model, g.provider, COUNT(*) AS requests,
                           COALESCE(SUM(g.prompt_tokens + g.completion_tokens), 0) AS tokens,
                           COALESCE(SUM(g.cost_usd), 0.0) AS cost_usd
                    FROM gateway_requests g
                    JOIN tenants t ON t.id = g.tenant_id
                    {where}
                    GROUP BY g.model_used, g.provider
                    ORDER BY requests DESC
                    """,
                    params,
                )
                by_model = [_json_safe(dict(r)) for r in cur.fetchall()]

        total = int(agg.get("total_requests") or 0)
        errors = int(agg.get("error_requests") or 0) + int(agg.get("blocked_requests") or 0)
        return {
            "window_hours": win_h,
            "percentile_method": "postgresql_percentile_cont",
            "total_requests": total,
            "upstream_success": int(agg.get("upstream_success") or 0),
            "cached_requests": int(agg.get("cached_requests") or 0),
            "error_requests": int(agg.get("error_requests") or 0),
            "blocked_requests": int(agg.get("blocked_requests") or 0),
            "total_prompt_tokens": int(agg.get("total_prompt_tokens") or 0),
            "total_completion_tokens": int(agg.get("total_completion_tokens") or 0),
            "total_tokens": int(agg.get("total_tokens") or 0),
            "error_rate_pct": round((errors / total) * 100, 2) if total else 0.0,
            "latency_percentiles": {
                "p50_ms": round(float(agg.get("p50_ms") or 0.0), 2),
                "p95_ms": round(float(agg.get("p95_ms") or 0.0), 2),
                "p99_ms": round(float(agg.get("p99_ms") or 0.0), 2),
                "avg_ms": round(float(agg.get("avg_ms") or 0.0), 2),
            },
            "series": series[-24:],
            "by_provider": by_provider,
            "by_model": by_model,
        }

    def get_analytics_summary(
        self, tenant_id: Optional[str] = None, workspace_id: Optional[str] = None
    ) -> dict[str, Any]:
        clauses: list[str] = []
        params_list: list[Any] = []
        if tenant_id:
            clauses.append("g.tenant_id = %s")
            params_list.append(tenant_id)
        if workspace_id:
            clauses.append("t.workspace_id = %s")
            params_list.append(workspace_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params = tuple(params_list)
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total_requests,
                        COUNT(*) FILTER (WHERE g.cache_hit) AS cache_hits,
                        COUNT(*) FILTER (WHERE g.guardrail_status = 'blocked') AS blocked_requests,
                        COUNT(*) FILTER (WHERE g.status = 'error') AS failed_requests,
                        COALESCE(SUM(g.prompt_tokens), 0) AS total_prompt_tokens,
                        COALESCE(SUM(g.completion_tokens), 0) AS total_completion_tokens,
                        COALESCE(SUM(g.prompt_tokens + g.completion_tokens), 0) AS total_tokens,
                        COALESCE(SUM(g.cost_usd), 0.0) AS total_cost_usd,
                        COALESCE(ROUND(AVG(g.latency_ms)::numeric, 2), 0.0) AS avg_latency_ms
                    FROM gateway_requests g
                    JOIN tenants t ON t.id = g.tenant_id
                    {where}
                    """,
                    params,
                )
                totals = _json_safe(dict(cur.fetchone() or {}))

                cur.execute(
                    f"""
                    SELECT g.provider, g.model_used, COUNT(*) AS requests,
                           COALESCE(SUM(g.cost_usd), 0.0) AS cost_usd,
                           COALESCE(ROUND(AVG(g.latency_ms)::numeric, 2), 0.0) AS avg_latency_ms
                    FROM gateway_requests g
                    JOIN tenants t ON t.id = g.tenant_id
                    {where}
                    GROUP BY g.provider, g.model_used
                    ORDER BY requests DESC
                    """,
                    params,
                )
                breakdown = [_json_safe(dict(r)) for r in cur.fetchall()]

        total_req = int(totals.get("total_requests") or 0)
        hits = int(totals.get("cache_hits") or 0)
        totals["cache_hit_rate_pct"] = round((hits / total_req) * 100.0, 1) if total_req else 0.0
        totals["breakdown"] = breakdown
        return totals

    def record_guardrail_event(
        self,
        *,
        tenant_id: str,
        rule_name: str,
        severity: str,
        blocked: bool,
        redacted_preview: str,
    ) -> None:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO guardrail_events (tenant_id, rule_name, severity, blocked, redacted_preview)
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (tenant_id, rule_name, severity, blocked, redacted_preview[:240]),
                )
            conn.commit()

    def list_guardrail_events(
        self, tenant_id: Optional[str] = None, workspace_id: Optional[str] = None, limit: int = 30
    ) -> list[dict[str, Any]]:
        row_limit = max(1, min(int(limit), 100))
        clauses: list[str] = []
        params: list[Any] = []
        if tenant_id:
            clauses.append("e.tenant_id = %s")
            params.append(tenant_id)
        if workspace_id:
            clauses.append("t.workspace_id = %s")
            params.append(workspace_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(row_limit)
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT e.id, e.tenant_id, e.rule_name, e.severity, e.blocked, e.redacted_preview, e.created_at
                    FROM guardrail_events e
                    JOIN tenants t ON t.id = e.tenant_id
                    {where}
                    ORDER BY e.created_at DESC
                    LIMIT %s
                    """,
                    tuple(params),
                )
                rows = cur.fetchall()
        return [_json_safe(dict(r)) for r in rows]

    def get_recent_requests(
        self, tenant_id: Optional[str] = None, workspace_id: Optional[str] = None, limit: int = 25
    ) -> list[dict[str, Any]]:
        row_limit = max(1, min(int(limit), 500))
        clauses: list[str] = []
        params: list[Any] = []
        if tenant_id:
            clauses.append("g.tenant_id = %s")
            params.append(tenant_id)
        if workspace_id:
            clauses.append("t.workspace_id = %s")
            params.append(workspace_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(row_limit)
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT g.id, g.request_id, g.tenant_id, g.model_requested, g.model_used, g.provider,
                           g.cache_hit, g.guardrail_status, g.prompt_tokens, g.completion_tokens,
                           g.cost_usd, g.estimated_cost_usd, g.cost_source, g.pricing_version,
                           g.price_known, g.possible_duplicate, g.lifecycle_state,
                           g.routing_reason, g.fallback_reason, g.latency_ms, g.status,
                           g.error_message, g.prompt_preview, g.created_at
                    FROM gateway_requests g
                    JOIN tenants t ON t.id = g.tenant_id
                    {where}
                    ORDER BY g.created_at DESC
                    LIMIT %s
                    """,
                    tuple(params),
                )
                rows = [_json_safe(dict(r)) for r in cur.fetchall()]
                req_ids = [r["request_id"] for r in rows if r.get("request_id")]
                attempts_by_req: dict[str, list[dict[str, Any]]] = {}
                if req_ids:
                    cur.execute(
                        """
                        SELECT request_id, attempt_number, provider, model, outcome,
                               error_class, error_message, latency_ms
                        FROM gateway_attempts
                        WHERE request_id = ANY(%s)
                        ORDER BY attempt_number ASC
                        """,
                        (req_ids,),
                    )
                    for a in cur.fetchall():
                        ad = _json_safe(dict(a))
                        attempts_by_req.setdefault(ad["request_id"], []).append(ad)
                for r in rows:
                    r["attempts"] = attempts_by_req.get(r.get("request_id") or "", [])
        return rows

    def save_recommendation(
        self,
        *,
        thread_id: str,
        tenant_id: Optional[str],
        workspace_id: Optional[str] = None,
        summary: str,
        projected_savings_pct: float,
        quality_score: float,
        proposed_policy: dict[str, Any],
        evidence: Optional[dict[str, Any]] = None,
        before_policy: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO finops_recommendations (
                        thread_id, tenant_id, workspace_id, summary, projected_savings_pct,
                        quality_score, proposed_policy, evidence, before_policy, status
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, 'awaiting_approval')
                    RETURNING *
                    """,
                    (
                        thread_id,
                        tenant_id,
                        workspace_id,
                        summary,
                        float(projected_savings_pct),
                        float(quality_score),
                        _json.dumps(_json_safe(proposed_policy)),
                        _json.dumps(_json_safe(evidence or {})),
                        _json.dumps(_json_safe(before_policy or {})),
                    ),
                )
                row = _json_safe(dict(cur.fetchone()))
            conn.commit()
        return row

    # ── Account Security (Email Verification, Password Reset, TOTP MFA, Sessions) ──

    # ── FinOps Intelligence (Forecasting, Anomalies, Model Comparison, Reconciliation) ──

    # ── Prompt Management (CRUD, Versioning, Rollback, Environments) ──

    # ── Milestone 5: Workspace Security Policy & Violation Analytics ──

    def remove_workspace_member(self, *, workspace_id: str, user_id: str) -> str:
        """Remove a member from a workspace. Returns 'removed', 'not_found', or 'last_owner'."""
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM workspaces WHERE id = %s FOR UPDATE", (workspace_id,))
                cur.execute(
                    "SELECT role FROM workspace_memberships WHERE workspace_id = %s AND user_id = %s",
                    (workspace_id, user_id),
                )
                row = cur.fetchone()
                if not row:
                    return "not_found"
                if row["role"] == "owner":
                    cur.execute(
                        "SELECT COUNT(*) AS cnt FROM workspace_memberships WHERE workspace_id = %s AND role = 'owner'",
                        (workspace_id,),
                    )
                    if int((cur.fetchone() or {}).get("cnt") or 0) <= 1:
                        return "last_owner"
                cur.execute(
                    "DELETE FROM workspace_memberships WHERE workspace_id = %s AND user_id = %s",
                    (workspace_id, user_id),
                )
            conn.commit()
        return "removed"

    def revoke_token(self, *, jti: str, user_id: str, exp_ts: int) -> None:
        if not jti:
            return
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO revoked_tokens (jti, user_id, expires_at)
                    VALUES (%s, %s, to_timestamp(%s))
                    ON CONFLICT (jti) DO NOTHING
                    """,
                    (jti, user_id, max(int(exp_ts), 1)),
                )
            conn.commit()

    def is_token_revoked(self, jti: str) -> bool:
        if not jti:
            return False
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 FROM revoked_tokens WHERE jti = %s LIMIT 1", (jti,))
                return cur.fetchone() is not None

    def upsert_workspace_provider(
        self,
        *,
        workspace_id: str,
        provider: str,
        api_key_enc: str,
        key_hint: str,
        base_url: str = "",
        is_enabled: bool = True,
    ) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO workspace_provider_configs (
                        workspace_id, provider, api_key_enc, key_hint, base_url, is_enabled, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, NOW())
                    ON CONFLICT (workspace_id, provider)
                    DO UPDATE SET
                        api_key_enc = CASE WHEN EXCLUDED.api_key_enc <> '' THEN EXCLUDED.api_key_enc ELSE workspace_provider_configs.api_key_enc END,
                        key_hint = CASE WHEN EXCLUDED.key_hint <> '' THEN EXCLUDED.key_hint ELSE workspace_provider_configs.key_hint END,
                        base_url = COALESCE(NULLIF(EXCLUDED.base_url, ''), workspace_provider_configs.base_url),
                        is_enabled = EXCLUDED.is_enabled,
                        updated_at = NOW()
                    RETURNING id, workspace_id, provider, key_hint, base_url, is_enabled, updated_at
                    """,
                    (workspace_id, provider, api_key_enc, key_hint, base_url, is_enabled),
                )
                row = _json_safe(dict(cur.fetchone()))
            conn.commit()
        return row

    # ── Account Security (Email Verification, Password Reset, TOTP MFA, Sessions) ──

    # ── FinOps Intelligence (Forecasting, Anomalies, Model Comparison, Reconciliation) ──

    # ── Prompt Management (CRUD, Versioning, Rollback, Environments) ──

    # ── Milestone 5: Workspace Security Policy & Violation Analytics ──

    # ── FinOps Intelligence (Forecasting, Anomalies, Model Comparison, Reconciliation) ──

    # ── Prompt Management (CRUD, Versioning, Rollback, Environments) ──

    # ── Milestone 5: Workspace Security Policy & Violation Analytics ──

    # ── Prompt Management (CRUD, Versioning, Rollback, Environments) ──

    # ── Milestone 5: Workspace Security Policy & Violation Analytics ──

    def list_workspace_providers(self, workspace_id: str, include_secrets: bool = False) -> list[dict[str, Any]]:
        cols = "id, workspace_id, provider, key_hint, base_url, is_enabled, updated_at"
        if include_secrets:
            cols += ", api_key_enc"
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT {cols} FROM workspace_provider_configs WHERE workspace_id = %s ORDER BY provider",
                    (workspace_id,),
                )
                rows = cur.fetchall()
        return [_json_safe(dict(r)) for r in rows]

    def delete_workspace_provider(self, workspace_id: str, provider: str) -> bool:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM workspace_provider_configs WHERE workspace_id = %s AND provider = %s RETURNING id",
                    (workspace_id, provider.lower().strip()),
                )
                row = cur.fetchone()
            conn.commit()
        return bool(row)

    def get_recommendation(self, rec_id: str, workspace_id: Optional[str] = None) -> Optional[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                if workspace_id:
                    cur.execute("SELECT * FROM finops_recommendations WHERE id = %s AND workspace_id = %s", (rec_id, workspace_id))
                else:
                    cur.execute("SELECT * FROM finops_recommendations WHERE id = %s", (rec_id,))
                row = cur.fetchone()
        return _json_safe(dict(row)) if row else None

    def list_recommendations(self, workspace_id: Optional[str] = None, limit: int = 20) -> list[dict[str, Any]]:
        lim = max(1, min(int(limit), 100))
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                if workspace_id:
                    cur.execute(
                        "SELECT * FROM finops_recommendations WHERE workspace_id = %s ORDER BY created_at DESC LIMIT %s",
                        (workspace_id, lim),
                    )
                else:
                    cur.execute("SELECT * FROM finops_recommendations ORDER BY created_at DESC LIMIT %s", (lim,))
                rows = cur.fetchall()
        return [_json_safe(dict(r)) for r in rows]

    def find_pending_recommendation(
        self, workspace_id: Optional[str], tenant_id: Optional[str]
    ) -> Optional[dict[str, Any]]:
        if not tenant_id:
            return None
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                if workspace_id:
                    cur.execute(
                        """
                        SELECT * FROM finops_recommendations
                        WHERE workspace_id = %s AND tenant_id = %s AND status = 'awaiting_approval'
                        ORDER BY created_at DESC LIMIT 1
                        """,
                        (workspace_id, tenant_id),
                    )
                else:
                    cur.execute(
                        """
                        SELECT * FROM finops_recommendations
                        WHERE tenant_id = %s AND status = 'awaiting_approval'
                        ORDER BY created_at DESC LIMIT 1
                        """,
                        (tenant_id,),
                    )
                row = cur.fetchone()
        return _json_safe(dict(row)) if row else None

    def approve_recommendation_atomic(
        self,
        *,
        rec_id: str,
        workspace_id: str,
        decision: str,
        human_comment: str = "",
        actor_user_id: Optional[str] = None,
        actor_email: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        """Atomically lock recommendation, update tenant policy if approved, and mark decision in one TX."""
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM finops_recommendations WHERE id = %s AND workspace_id = %s FOR UPDATE",
                    (rec_id, workspace_id),
                )
                rec = cur.fetchone()
                if not rec:
                    conn.rollback()
                    return None
                if rec["status"] != "awaiting_approval":
                    conn.rollback()
                    return {"already_decided": True, **_json_safe(dict(rec))}

                policy = rec.get("proposed_policy") or {}
                target_tid = policy.get("tenant_id") or rec.get("tenant_id")
                after_policy: Optional[dict[str, Any]] = None
                if decision == "approved" and not target_tid:
                    conn.rollback()
                    return {"target_missing": True}
                if decision == "approved":
                    cur.execute(
                        """
                        SELECT id, routing_mode, cache_threshold, primary_model, fallback_model
                        FROM tenants
                        WHERE id = %s AND workspace_id = %s
                        FOR UPDATE
                        """,
                        (str(target_tid), workspace_id),
                    )
                    cur_t = cur.fetchone()
                    if not cur_t:
                        conn.rollback()
                        return {"target_missing": True}
                    before = rec.get("before_policy") or {}
                    diff: dict[str, Any] = {}
                    for k in ("routing_mode", "cache_threshold", "primary_model", "fallback_model"):
                        if k in before and before[k] is not None:
                            b_val = before[k]
                            c_val = cur_t.get(k)
                            if k == "cache_threshold":
                                if abs(float(b_val) - float(c_val)) > 1e-6:
                                    diff[k] = {"before": float(b_val), "current": float(c_val)}
                            elif str(b_val) != str(c_val):
                                diff[k] = {"before": b_val, "current": c_val}
                    if diff:
                        cur.execute(
                            """
                            UPDATE finops_recommendations
                            SET status = 'stale',
                                human_comment = COALESCE(NULLIF(%s, ''), human_comment),
                                decided_at = NOW()
                            WHERE id = %s AND workspace_id = %s
                            RETURNING *
                            """,
                            (human_comment, rec_id, workspace_id),
                        )
                        stale_row = _json_safe(dict(cur.fetchone()))
                        conn.commit()
                        return {"stale": True, "diff": diff, **stale_row}

                    cur.execute(
                        """
                        UPDATE tenants
                        SET routing_mode = COALESCE(%s, routing_mode),
                            cache_threshold = COALESCE(%s, cache_threshold),
                            updated_at = NOW()
                        WHERE id = %s AND workspace_id = %s
                        RETURNING id, routing_mode, cache_threshold
                        """,
                        (policy.get("routing_mode"), policy.get("cache_threshold"), str(target_tid), workspace_id),
                    )
                    updated_t = cur.fetchone()
                    if not updated_t:
                        conn.rollback()
                        return {"target_missing": True}
                    after_policy = {
                        "tenant_id": str(updated_t["id"]),
                        "routing_mode": updated_t["routing_mode"],
                        "cache_threshold": updated_t["cache_threshold"],
                    }

                cur.execute(
                    """
                    UPDATE finops_recommendations
                    SET status = %s,
                        human_comment = %s,
                        after_policy = COALESCE(%s::jsonb, after_policy),
                        approved_by_user_id = COALESCE(%s, approved_by_user_id),
                        approved_by_email = COALESCE(%s, approved_by_email),
                        decided_at = NOW()
                    WHERE id = %s AND workspace_id = %s
                    RETURNING *
                    """,
                    (
                        decision,
                        human_comment,
                        _json.dumps(_json_safe(after_policy)) if after_policy is not None else None,
                        actor_user_id,
                        actor_email,
                        rec_id,
                        workspace_id,
                    ),
                )
                row = _json_safe(dict(cur.fetchone()))
                cur.execute(
                    """
                    INSERT INTO admin_audit_logs (
                        workspace_id, actor_user_id, actor_email, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, %s, %s, %s, 'finops_recommendation', %s, %s::jsonb)
                    """,
                    (
                        workspace_id,
                        actor_user_id,
                        actor_email or "",
                        f"finops.recommendation_{decision}",
                        str(rec_id),
                        _json.dumps(
                            {
                                "comment": human_comment,
                                "before_policy": row.get("before_policy"),
                                "after_policy": row.get("after_policy"),
                            }
                        ),
                    ),
                )
            conn.commit()
        return row

    # ── Account Security (Email Verification, Password Reset, TOTP MFA, Sessions) ──

    # ── FinOps Intelligence (Forecasting, Anomalies, Model Comparison, Reconciliation) ──

    # ── Prompt Management (CRUD, Versioning, Rollback, Environments) ──

    # ── Milestone 5: Workspace Security Policy & Violation Analytics ──

    def get_finops_overview(self, workspace_id: str, window_days: int = 30) -> dict[str, Any]:
        """Return real workspace FinOps budget utilization, reservation state, and cost-source breakdown."""
        days = max(1, min(int(window_days), 365))
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        t.id,
                        t.name,
                        t.routing_mode,
                        t.cache_threshold,
                        t.primary_model,
                        t.fallback_model,
                        t.daily_budget_usd,
                        COALESCE((
                            SELECT SUM(r.cost_usd)
                            FROM gateway_requests r
                            WHERE r.tenant_id = t.id
                              AND r.created_at >= CURRENT_DATE
                        ), 0) AS today_spent_usd,
                        COALESCE((
                            SELECT SUM(b.reserved_usd)
                            FROM budget_reservations b
                            WHERE b.tenant_id = t.id
                              AND b.status = 'active'
                              AND b.expires_at > NOW()
                        ), 0) AS active_reserved_usd
                    FROM tenants t
                    WHERE t.workspace_id = %s
                    ORDER BY t.created_at ASC
                    """,
                    (workspace_id,),
                )
                app_rows = cur.fetchall()

                cur.execute(
                    """
                    SELECT
                        COUNT(*)::INT AS total_requests,
                        COALESCE(SUM(r.cost_usd), 0) AS window_spend_usd,
                        COALESCE(SUM(CASE WHEN r.cost_source = 'provider' THEN r.cost_usd ELSE 0 END), 0) AS provider_reported_cost_usd,
                        COALESCE(SUM(CASE WHEN r.cost_source != 'provider' THEN r.cost_usd ELSE 0 END), 0) AS estimated_cost_usd,
                        COALESCE(SUM(CASE WHEN r.price_known = FALSE THEN 1 ELSE 0 END), 0)::INT AS unknown_price_requests,
                        COALESCE(SUM(CASE WHEN r.possible_duplicate = TRUE THEN 1 ELSE 0 END), 0)::INT AS possible_duplicate_requests,
                        COALESCE(SUM(CASE WHEN r.cache_hit = TRUE THEN 1 ELSE 0 END), 0)::INT AS cache_hits
                    FROM gateway_requests r
                    JOIN tenants t ON t.id = r.tenant_id
                    WHERE t.workspace_id = %s
                      AND r.created_at >= NOW() - (%s || ' days')::INTERVAL
                    """,
                    (workspace_id, days),
                )
                agg = dict(cur.fetchone() or {})

        applications: list[dict[str, Any]] = []
        total_daily_budget = 0.0
        total_today_spent = 0.0
        total_active_reserved = 0.0
        for row in app_rows:
            budget = float(row.get("daily_budget_usd") or 0.0)
            spent = float(row.get("today_spent_usd") or 0.0)
            reserved = float(row.get("active_reserved_usd") or 0.0)
            committed = spent + reserved
            remaining = max(0.0, budget - committed)
            util_pct = round(min(100.0, (committed / budget) * 100.0), 1) if budget > 0 else 0.0
            total_daily_budget += budget
            total_today_spent += spent
            total_active_reserved += reserved
            applications.append(
                {
                    "tenant_id": str(row["id"]),
                    "name": row["name"],
                    "routing_mode": row["routing_mode"],
                    "cache_threshold": float(row["cache_threshold"]),
                    "primary_model": row["primary_model"],
                    "fallback_model": row["fallback_model"],
                    "daily_budget_usd": round(budget, 6),
                    "today_spent_usd": round(spent, 6),
                    "active_reserved_usd": round(reserved, 6),
                    "remaining_budget_usd": round(remaining, 6),
                    "utilization_pct": util_pct,
                }
            )

        total_reqs = int(agg.get("total_requests") or 0)
        cache_hits = int(agg.get("cache_hits") or 0)
        return {
            "workspace_id": workspace_id,
            "window_days": days,
            "total_daily_budget_usd": round(total_daily_budget, 6),
            "total_today_spent_usd": round(total_today_spent, 6),
            "total_active_reserved_usd": round(total_active_reserved, 6),
            "total_remaining_budget_usd": round(max(0.0, total_daily_budget - total_today_spent - total_active_reserved), 6),
            "window_requests": total_reqs,
            "window_spend_usd": round(float(agg.get("window_spend_usd") or 0.0), 6),
            "provider_reported_cost_usd": round(float(agg.get("provider_reported_cost_usd") or 0.0), 6),
            "estimated_cost_usd": round(float(agg.get("estimated_cost_usd") or 0.0), 6),
            "unknown_price_requests": int(agg.get("unknown_price_requests") or 0),
            "possible_duplicate_requests": int(agg.get("possible_duplicate_requests") or 0),
            "cache_hits": cache_hits,
            "cache_hit_rate_pct": round((cache_hits / total_reqs) * 100.0, 2) if total_reqs > 0 else 0.0,
            "applications": applications,
        }

    def revert_recommendation_atomic(
        self,
        *,
        rec_id: str,
        workspace_id: str,
        actor_user_id: Optional[str] = None,
        actor_email: Optional[str] = None,
        comment: str = "",
    ) -> Optional[dict[str, Any]]:
        """Atomically revert an approved FinOps recommendation back to its before_policy snapshot."""
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM finops_recommendations WHERE id = %s AND workspace_id = %s FOR UPDATE",
                    (rec_id, workspace_id),
                )
                rec = cur.fetchone()
                if not rec:
                    conn.rollback()
                    return None
                if rec["status"] != "approved":
                    conn.rollback()
                    return {"not_approved": True, **_json_safe(dict(rec))}

                before = rec.get("before_policy") or {}
                target_tid = before.get("tenant_id") or rec.get("tenant_id")
                if not target_tid:
                    conn.rollback()
                    return {"target_missing": True}

                cur.execute(
                    """
                    UPDATE tenants
                    SET routing_mode = COALESCE(%s, routing_mode),
                        cache_threshold = COALESCE(%s, cache_threshold),
                        updated_at = NOW()
                    WHERE id = %s AND workspace_id = %s
                    RETURNING id, routing_mode, cache_threshold
                    """,
                    (before.get("routing_mode"), before.get("cache_threshold"), str(target_tid), workspace_id),
                )
                restored = cur.fetchone()
                if not restored:
                    conn.rollback()
                    return {"target_missing": True}

                cur.execute(
                    """
                    UPDATE finops_recommendations
                    SET status = 'reverted',
                        reverted_at = NOW(),
                        reverted_by_email = COALESCE(%s, reverted_by_email),
                        human_comment = COALESCE(NULLIF(%s, ''), human_comment)
                    WHERE id = %s AND workspace_id = %s
                    RETURNING *
                    """,
                    (actor_email, comment, rec_id, workspace_id),
                )
                row = _json_safe(dict(cur.fetchone()))
                cur.execute(
                    """
                    INSERT INTO admin_audit_logs (
                        workspace_id, actor_user_id, actor_email, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, %s, %s, 'finops.recommendation_reverted', 'finops_recommendation', %s, %s::jsonb)
                    """,
                    (
                        workspace_id,
                        actor_user_id,
                        actor_email or "",
                        str(rec_id),
                        _json.dumps({"comment": comment, "restored_policy": before}),
                    ),
                )
            conn.commit()
        return row

    # ── Account Security (Email Verification, Password Reset, TOTP MFA, Sessions) ──

    def get_user_by_id(self, user_id: str) -> Optional[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, email, full_name, password_hash, is_active,
                           email_verified, email_verified_at,
                           mfa_enabled, mfa_secret_enc, mfa_pending_secret_enc, mfa_verified_at
                    FROM users
                    WHERE id = %s
                    """,
                    (user_id,),
                )
                row = cur.fetchone()
                return _json_safe(dict(row)) if row else None

    def create_email_verification_token(self, user_id: str, token_hash: str, ttl_seconds: int = 86400) -> None:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO email_verification_tokens (user_id, token_hash, expires_at)
                    VALUES (%s, %s, NOW() + (%s || ' seconds')::INTERVAL)
                    """,
                    (user_id, token_hash, int(ttl_seconds)),
                )
            conn.commit()

    def consume_email_verification_token(self, token_hash: str) -> Optional[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE email_verification_tokens
                    SET used_at = NOW()
                    WHERE token_hash = %s
                      AND used_at IS NULL
                      AND expires_at > NOW()
                    RETURNING user_id
                    """,
                    (token_hash,),
                )
                tok = cur.fetchone()
                if not tok:
                    conn.rollback()
                    return None
                cur.execute(
                    """
                    UPDATE users
                    SET email_verified = TRUE, email_verified_at = NOW()
                    WHERE id = %s
                    RETURNING id, email, full_name, email_verified, email_verified_at
                    """,
                    (str(tok["user_id"]),),
                )
                user_row = cur.fetchone()
            conn.commit()
        return _json_safe(dict(user_row)) if user_row else None

    def create_password_reset_token(self, user_id: str, token_hash: str, ttl_seconds: int = 1800) -> None:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO password_reset_tokens (user_id, token_hash, expires_at)
                    VALUES (%s, %s, NOW() + (%s || ' seconds')::INTERVAL)
                    """,
                    (user_id, token_hash, int(ttl_seconds)),
                )
            conn.commit()

    def consume_password_reset_token(self, token_hash: str, new_password_hash: str) -> Optional[str]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE password_reset_tokens
                    SET used_at = NOW()
                    WHERE token_hash = %s
                      AND used_at IS NULL
                      AND expires_at > NOW()
                    RETURNING user_id
                    """,
                    (token_hash,),
                )
                tok = cur.fetchone()
                if not tok:
                    conn.rollback()
                    return None
                uid = str(tok["user_id"])
                cur.execute("UPDATE users SET password_hash = %s WHERE id = %s", (new_password_hash, uid))
                cur.execute(
                    """
                    UPDATE user_sessions
                    SET revoked_at = NOW()
                    WHERE user_id = %s AND revoked_at IS NULL
                    RETURNING token_jti, EXTRACT(EPOCH FROM expires_at)::BIGINT AS exp_ts
                    """,
                    (uid,),
                )
                for srow in cur.fetchall():
                    cur.execute(
                        """
                        INSERT INTO revoked_tokens (jti, user_id, expires_at)
                        VALUES (%s, %s, TO_TIMESTAMP(%s))
                        ON CONFLICT (jti) DO NOTHING
                        """,
                        (srow["token_jti"], uid, int(srow["exp_ts"])),
                    )
            conn.commit()
        return uid

    def set_pending_mfa_secret(self, user_id: str, secret_enc: str) -> None:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute("UPDATE users SET mfa_pending_secret_enc = %s WHERE id = %s", (secret_enc, user_id))
            conn.commit()

    def enable_mfa(self, user_id: str, recovery_code_hashes: list[str]) -> None:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE users
                    SET mfa_enabled = TRUE,
                        mfa_secret_enc = mfa_pending_secret_enc,
                        mfa_pending_secret_enc = '',
                        mfa_verified_at = NOW()
                    WHERE id = %s AND mfa_pending_secret_enc != ''
                    RETURNING id
                    """,
                    (user_id,),
                )
                if not cur.fetchone():
                    conn.rollback()
                    raise ValueError("No pending MFA setup found")
                cur.execute("DELETE FROM mfa_recovery_codes WHERE user_id = %s", (user_id,))
                for chash in recovery_code_hashes:
                    cur.execute(
                        "INSERT INTO mfa_recovery_codes (user_id, code_hash) VALUES (%s, %s)",
                        (user_id, chash),
                    )
            conn.commit()

    def disable_mfa(self, user_id: str) -> None:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE users
                    SET mfa_enabled = FALSE,
                        mfa_secret_enc = '',
                        mfa_pending_secret_enc = ''
                    WHERE id = %s
                    """,
                    (user_id,),
                )
                cur.execute("DELETE FROM mfa_recovery_codes WHERE user_id = %s", (user_id,))
            conn.commit()

    def consume_mfa_recovery_code(self, user_id: str, code_hash: str) -> bool:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE mfa_recovery_codes
                    SET used_at = NOW()
                    WHERE id = (
                        SELECT id FROM mfa_recovery_codes
                        WHERE user_id = %s AND code_hash = %s AND used_at IS NULL
                        LIMIT 1
                        FOR UPDATE
                    )
                    RETURNING id
                    """,
                    (user_id, code_hash),
                )
                ok = cur.fetchone() is not None
            conn.commit()
        return ok


    # ── Milestone 5: Workspace Security Policy & Violation Analytics ──

    def replace_mfa_recovery_codes(self, user_id: str, recovery_code_hashes: list[str]) -> None:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM mfa_recovery_codes WHERE user_id = %s", (user_id,))
                for chash in recovery_code_hashes:
                    cur.execute(
                        "INSERT INTO mfa_recovery_codes (user_id, code_hash) VALUES (%s, %s)",
                        (user_id, chash),
                    )
            conn.commit()

    def create_user_session(
        self,
        *,
        user_id: str,
        workspace_id: str,
        token_jti: str,
        ip_address: str,
        user_agent: str,
        expires_at_ts: int,
    ) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_sessions (user_id, workspace_id, token_jti, ip_address, user_agent, expires_at)
                    VALUES (%s, %s, %s, %s, %s, TO_TIMESTAMP(%s))
                    RETURNING id, user_id, workspace_id, token_jti, ip_address, user_agent, created_at, expires_at
                    """,
                    (user_id, workspace_id, token_jti, ip_address[:64], user_agent[:256], int(expires_at_ts)),
                )
                row = _json_safe(dict(cur.fetchone()))
            conn.commit()
        return row

    def list_user_sessions(self, user_id: str) -> list[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, workspace_id, token_jti, ip_address, user_agent, created_at, last_seen_at, expires_at
                    FROM user_sessions
                    WHERE user_id = %s
                      AND revoked_at IS NULL
                      AND expires_at > NOW()
                    ORDER BY created_at DESC
                    """,
                    (user_id,),
                )
                return [_json_safe(dict(r)) for r in cur.fetchall()]

    def revoke_user_session(self, user_id: str, session_id: str) -> bool:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE user_sessions
                    SET revoked_at = NOW()
                    WHERE id = %s AND user_id = %s AND revoked_at IS NULL
                    RETURNING token_jti, EXTRACT(EPOCH FROM expires_at)::BIGINT AS exp_ts
                    """,
                    (session_id, user_id),
                )
                row = cur.fetchone()
                if not row:
                    conn.rollback()
                    return False
                cur.execute(
                    """
                    INSERT INTO revoked_tokens (jti, user_id, expires_at)
                    VALUES (%s, %s, TO_TIMESTAMP(%s))
                    ON CONFLICT (jti) DO NOTHING
                    """,
                    (row["token_jti"], user_id, int(row["exp_ts"])),
                )
            conn.commit()
        return True

    def revoke_other_user_sessions(self, user_id: str, keep_jti: str) -> int:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE user_sessions
                    SET revoked_at = NOW()
                    WHERE user_id = %s AND token_jti != %s AND revoked_at IS NULL
                    RETURNING token_jti, EXTRACT(EPOCH FROM expires_at)::BIGINT AS exp_ts
                    """,
                    (user_id, keep_jti),
                )
                rows = cur.fetchall()
                for row in rows:
                    cur.execute(
                        """
                        INSERT INTO revoked_tokens (jti, user_id, expires_at)
                        VALUES (%s, %s, TO_TIMESTAMP(%s))
                        ON CONFLICT (jti) DO NOTHING
                        """,
                        (row["token_jti"], user_id, int(row["exp_ts"])),
                    )
            conn.commit()
        return len(rows)

    # ── FinOps Intelligence (Forecasting, Anomalies, Model Comparison, Reconciliation) ──

    def list_active_workspaces(self) -> list[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id, name FROM workspaces ORDER BY created_at ASC")
                return [_json_safe(dict(r)) for r in cur.fetchall()]

    def get_provider_window_spend(self, workspace_id: str, provider: str, window_days: int = 30) -> float:
        days = max(1, min(int(window_days), 365))
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT COALESCE(SUM(r.cost_usd), 0) AS spend_usd
                    FROM gateway_requests r
                    JOIN tenants t ON t.id = r.tenant_id
                    WHERE t.workspace_id = %s
                      AND r.provider = %s
                      AND r.created_at >= NOW() - (%s || ' days')::INTERVAL
                    """,
                    (workspace_id, provider, days),
                )
                row = cur.fetchone() or {}
        return round(float(row.get("spend_usd") or 0.0), 6)

    def record_finops_reconciliation(
        self,
        *,
        workspace_id: str,
        provider: str,
        window_days: int,
        status: str,
        aegisgate_cost_usd: float,
        provider_cost_usd: Optional[float],
        variance_usd: Optional[float],
        details: dict[str, Any],
    ) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO finops_reconciliations (
                        workspace_id, provider, window_days, status,
                        aegisgate_cost_usd, provider_cost_usd, variance_usd, details
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    RETURNING *
                    """,
                    (
                        workspace_id,
                        provider,
                        int(window_days),
                        status,
                        float(aegisgate_cost_usd),
                        provider_cost_usd,
                        variance_usd,
                        _json.dumps(_json_safe(details)),
                    ),
                )
                row = _json_safe(dict(cur.fetchone()))
            conn.commit()
        return row

    def record_finops_schedule_run(
        self,
        *,
        workspace_id: str,
        recommendations_created: int,
        status: str = "completed",
        details: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO finops_schedule_runs (workspace_id, recommendations_created, status, details)
                    VALUES (%s, %s, %s, %s::jsonb)
                    RETURNING *
                    """,
                    (workspace_id, int(recommendations_created), status, _json.dumps(_json_safe(details or {}))),
                )
                row = _json_safe(dict(cur.fetchone()))
            conn.commit()
        return row

    def get_finops_intelligence(self, workspace_id: str, window_days: int = 30) -> dict[str, Any]:
        from app.finops_agent import compute_finops_intelligence

        days = max(1, min(int(window_days), 365))
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        DATE(r.created_at)::TEXT AS day,
                        COALESCE(SUM(r.cost_usd), 0) AS spend_usd,
                        COUNT(*)::INT AS requests
                    FROM gateway_requests r
                    JOIN tenants t ON t.id = r.tenant_id
                    WHERE t.workspace_id = %s
                      AND r.created_at >= NOW() - (%s || ' days')::INTERVAL
                    GROUP BY DATE(r.created_at)
                    ORDER BY DATE(r.created_at) ASC
                    """,
                    (workspace_id, days),
                )
                daily_rows = [dict(r) for r in cur.fetchall()]

                cur.execute(
                    """
                    SELECT
                        r.model_used AS model,
                        r.provider AS provider,
                        COUNT(*)::INT AS requests,
                        COALESCE(SUM(r.prompt_tokens), 0)::BIGINT AS prompt_tokens,
                        COALESCE(SUM(r.completion_tokens), 0)::BIGINT AS completion_tokens,
                        COALESCE(SUM(r.cost_usd), 0) AS cost_usd,
                        COALESCE(SUM(CASE WHEN r.cache_hit = TRUE THEN 1 ELSE 0 END), 0)::INT AS cache_hits
                    FROM gateway_requests r
                    JOIN tenants t ON t.id = r.tenant_id
                    WHERE t.workspace_id = %s
                      AND r.created_at >= NOW() - (%s || ' days')::INTERVAL
                    GROUP BY r.model_used, r.provider
                    ORDER BY cost_usd DESC
                    """,
                    (workspace_id, days),
                )
                model_rows = [dict(r) for r in cur.fetchall()]

                cur.execute(
                    """
                    SELECT * FROM finops_reconciliations
                    WHERE workspace_id = %s
                    ORDER BY created_at DESC
                    LIMIT 10
                    """,
                    (workspace_id,),
                )
                recons = [_json_safe(dict(r)) for r in cur.fetchall()]

                cur.execute(
                    """
                    SELECT * FROM finops_schedule_runs
                    WHERE workspace_id = %s
                    ORDER BY created_at DESC
                    LIMIT 5
                    """,
                    (workspace_id,),
                )
                sched_runs = [_json_safe(dict(r)) for r in cur.fetchall()]

        return compute_finops_intelligence(
            workspace_id=workspace_id,
            window_days=days,
            daily_rows=daily_rows,
            model_rows=model_rows,
            reconciliations=recons,
            schedule_runs=sched_runs,
        )

    # ── Prompt Management (CRUD, Versioning, Rollback, Environments) ──

    def list_prompt_templates(self, workspace_id: str, environment: Optional[str] = None) -> list[dict[str, Any]]:
        env_filter = "AND pt.environment = %s" if environment else ""
        params: list[Any] = [workspace_id]
        if environment:
            params.append(environment)
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        pt.id, pt.workspace_id, pt.name, pt.description, pt.environment,
                        pt.active_version, pt.created_at, pt.updated_at,
                        pv.model AS active_model,
                        pv.content AS active_content,
                        pv.variables AS active_variables,
                        pv.commit_note AS active_commit_note,
                        (SELECT COUNT(*)::INT FROM prompt_template_versions v WHERE v.template_id = pt.id) AS version_count
                    FROM prompt_templates pt
                    LEFT JOIN prompt_template_versions pv
                      ON pv.template_id = pt.id AND pv.version_number = pt.active_version
                    WHERE pt.workspace_id = %s {env_filter}
                    ORDER BY pt.updated_at DESC
                    """,
                    tuple(params),
                )
                return [_json_safe(dict(r)) for r in cur.fetchall()]

    def get_prompt_template(self, workspace_id: str, template_id: str) -> Optional[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM prompt_templates WHERE id = %s AND workspace_id = %s",
                    (template_id, workspace_id),
                )
                tpl = cur.fetchone()
                if not tpl:
                    return None
                cur.execute(
                    "SELECT * FROM prompt_template_versions WHERE template_id = %s ORDER BY version_number DESC",
                    (template_id,),
                )
                versions = [_json_safe(dict(v)) for v in cur.fetchall()]
        out = _json_safe(dict(tpl))
        active = next((v for v in versions if v["version_number"] == out["active_version"]), versions[0] if versions else None)
        out["active_model"] = active["model"] if active else "auto"
        out["active_content"] = active["content"] if active else ""
        out["active_variables"] = active["variables"] if active else []
        out["versions"] = versions
        return out

    def create_prompt_template(
        self,
        *,
        workspace_id: str,
        name: str,
        description: str = "",
        environment: str = "production",
        model: str = "auto",
        content: str,
        variables: list[str],
        commit_note: str = "Initial version",
        created_by: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO prompt_templates (workspace_id, name, description, environment, active_version, created_by)
                    VALUES (%s, %s, %s, %s, 1, %s)
                    RETURNING id
                    """,
                    (workspace_id, name.strip(), description.strip(), environment, created_by),
                )
                tid = str(cur.fetchone()["id"])
                cur.execute(
                    """
                    INSERT INTO prompt_template_versions (template_id, version_number, model, content, variables, commit_note, created_by)
                    VALUES (%s, 1, %s, %s, %s::jsonb, %s, %s)
                    """,
                    (tid, model, content, _json.dumps(variables), commit_note, created_by),
                )
            conn.commit()
        return self.get_prompt_template(workspace_id, tid) or {}

    def create_prompt_version(
        self,
        *,
        workspace_id: str,
        template_id: str,
        model: str,
        content: str,
        variables: list[str],
        commit_note: str = "",
        environment: Optional[str] = None,
        created_by: Optional[str] = None,
    ) -> Optional[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM prompt_templates WHERE id = %s AND workspace_id = %s FOR UPDATE",
                    (template_id, workspace_id),
                )
                if not cur.fetchone():
                    conn.rollback()
                    return None
                cur.execute(
                    "SELECT COALESCE(MAX(version_number), 0) + 1 AS next_v FROM prompt_template_versions WHERE template_id = %s",
                    (template_id,),
                )
                next_v = int(cur.fetchone()["next_v"])
                cur.execute(
                    """
                    INSERT INTO prompt_template_versions (template_id, version_number, model, content, variables, commit_note, created_by)
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s)
                    """,
                    (template_id, next_v, model, content, _json.dumps(variables), commit_note, created_by),
                )
                cur.execute(
                    """
                    UPDATE prompt_templates
                    SET active_version = %s,
                        environment = COALESCE(%s, environment),
                        updated_at = NOW()
                    WHERE id = %s AND workspace_id = %s
                    """,
                    (next_v, environment, template_id, workspace_id),
                )
            conn.commit()
        return self.get_prompt_template(workspace_id, template_id)

    def rollback_prompt_version(self, *, workspace_id: str, template_id: str, version_number: int) -> Optional[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM prompt_template_versions v JOIN prompt_templates t ON t.id = v.template_id "
                    "WHERE t.id = %s AND t.workspace_id = %s AND v.version_number = %s",
                    (template_id, workspace_id, int(version_number)),
                )
                if not cur.fetchone():
                    conn.rollback()
                    return None
                cur.execute(
                    "UPDATE prompt_templates SET active_version = %s, updated_at = NOW() WHERE id = %s AND workspace_id = %s",
                    (int(version_number), template_id, workspace_id),
                )
            conn.commit()
        return self.get_prompt_template(workspace_id, template_id)

    def delete_prompt_template(self, *, workspace_id: str, template_id: str) -> bool:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM prompt_templates WHERE id = %s AND workspace_id = %s RETURNING id",
                    (template_id, workspace_id),
                )
                ok = cur.fetchone() is not None
            conn.commit()
        return ok

    # ── Milestone 5: Workspace Security Policy & Violation Analytics ──

    def get_workspace_security_policy(self, workspace_id: str) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT security_policy FROM workspaces WHERE id = %s", (workspace_id,))
                row = cur.fetchone()
        return dict((row or {}).get("security_policy") or {})

    def update_workspace_security_policy(self, workspace_id: str, policy: dict[str, Any]) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE workspaces
                    SET security_policy = %s::jsonb
                    WHERE id = %s
                    RETURNING security_policy
                    """,
                    (_json.dumps(_json_safe(policy)), workspace_id),
                )
                row = cur.fetchone()
            conn.commit()
        return dict((row or {}).get("security_policy") or {})

    def get_security_violation_analytics(self, workspace_id: str, limit: int = 20) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        COUNT(*)::INT AS total_events,
                        COALESCE(SUM(CASE WHEN ge.blocked = TRUE THEN 1 ELSE 0 END), 0)::INT AS blocked_events,
                        COALESCE(SUM(CASE WHEN ge.blocked = FALSE THEN 1 ELSE 0 END), 0)::INT AS redacted_events
                    FROM guardrail_events ge
                    JOIN tenants t ON t.id = ge.tenant_id
                    WHERE t.workspace_id = %s
                    """,
                    (workspace_id,),
                )
                totals = dict(cur.fetchone() or {})
                cur.execute(
                    """
                    SELECT ge.rule_name, ge.severity, COUNT(*)::INT AS count
                    FROM guardrail_events ge
                    JOIN tenants t ON t.id = ge.tenant_id
                    WHERE t.workspace_id = %s
                    GROUP BY ge.rule_name, ge.severity
                    ORDER BY count DESC
                    LIMIT %s
                    """,
                    (workspace_id, int(limit)),
                )
                by_rule = [_json_safe(dict(r)) for r in cur.fetchall()]
        return {
            "workspace_id": workspace_id,
            "total_events": int(totals.get("total_events") or 0),
            "blocked_events": int(totals.get("blocked_events") or 0),
            "redacted_events": int(totals.get("redacted_events") or 0),
            "by_rule": by_rule,
        }


    # ── Milestone 6: LLM Observability (Traces, Spans, Error Classification, Availability) ──

    def save_request_trace(self, request_id: str, trace_id: str, trace_spans: list[dict[str, Any]]) -> None:
        if not request_id:
            return
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE gateway_requests
                    SET trace_id = %s, trace_spans = %s::jsonb
                    WHERE request_id = %s
                    """,
                    (trace_id, _json.dumps(_json_safe(trace_spans)), request_id),
                )
            conn.commit()

    def get_request_trace(self, workspace_id: str, request_id: str) -> Optional[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT r.*, t.name AS tenant_name
                    FROM gateway_requests r
                    JOIN tenants t ON t.id = r.tenant_id
                    WHERE r.request_id = %s AND t.workspace_id = %s
                    LIMIT 1
                    """,
                    (request_id, workspace_id),
                )
                row = cur.fetchone()
                if not row:
                    return None
                cur.execute(
                    """
                    SELECT attempt_number, provider, model, outcome, error_class, latency_ms, created_at
                    FROM gateway_attempts
                    WHERE request_id = %s
                    ORDER BY attempt_number ASC
                    """,
                    (request_id,),
                )
                attempts = [_json_safe(dict(a)) for a in cur.fetchall()]
        out = _json_safe(dict(row))
        out["attempts"] = attempts
        return out

    def get_observability_overview(self, workspace_id: str, window_hours: int = 24) -> dict[str, Any]:
        hrs = max(1, min(int(window_hours), 720))
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        r.provider,
                        COUNT(*)::INT AS total_attempts,
                        COALESCE(SUM(CASE WHEN r.outcome = 'success' THEN 1 ELSE 0 END), 0)::INT AS success_attempts,
                        COALESCE(AVG(r.latency_ms), 0) AS avg_latency_ms
                    FROM gateway_attempts r
                    JOIN tenants t ON t.id = r.tenant_id
                    WHERE t.workspace_id = %s
                      AND r.created_at >= NOW() - (%s || ' hours')::INTERVAL
                    GROUP BY r.provider
                    ORDER BY total_attempts DESC
                    """,
                    (workspace_id, hrs),
                )
                prov_rows = cur.fetchall()

                cur.execute(
                    """
                    SELECT
                        COALESCE(NULLIF(r.error_class, ''), 'none') AS error_class,
                        COUNT(*)::INT AS count
                    FROM gateway_attempts r
                    JOIN tenants t ON t.id = r.tenant_id
                    WHERE t.workspace_id = %s
                      AND r.outcome != 'success'
                      AND r.created_at >= NOW() - (%s || ' hours')::INTERVAL
                    GROUP BY COALESCE(NULLIF(r.error_class, ''), 'none')
                    ORDER BY count DESC
                    """,
                    (workspace_id, hrs),
                )
                err_rows = [_json_safe(dict(e)) for e in cur.fetchall()]

                cur.execute(
                    """
                    SELECT
                        COUNT(*)::INT AS total_requests,
                        COALESCE(SUM(CASE WHEN gr.cache_hit = TRUE THEN 1 ELSE 0 END), 0)::INT AS cache_hits,
                        COALESCE(SUM(CASE WHEN COALESCE(NULLIF(gr.fallback_reason, ''), '') != '' THEN 1 ELSE 0 END), 0)::INT AS fallback_requests
                    FROM gateway_requests gr
                    JOIN tenants t ON t.id = gr.tenant_id
                    WHERE t.workspace_id = %s
                      AND gr.created_at >= NOW() - (%s || ' hours')::INTERVAL
                    """,
                    (workspace_id, hrs),
                )
                req_agg = dict(cur.fetchone() or {})

        provider_availability = []
        for p in prov_rows:
            tot = int(p.get("total_attempts") or 0)
            ok = int(p.get("success_attempts") or 0)
            provider_availability.append(
                {
                    "provider": p["provider"],
                    "total_attempts": tot,
                    "success_attempts": ok,
                    "availability_pct": round((ok / tot) * 100.0, 2) if tot > 0 else 100.0,
                    "avg_latency_ms": round(float(p.get("avg_latency_ms") or 0.0), 2),
                }
            )
        total_reqs = int(req_agg.get("total_requests") or 0)
        return {
            "workspace_id": workspace_id,
            "window_hours": hrs,
            "total_requests": total_reqs,
            "cache_hits": int(req_agg.get("cache_hits") or 0),
            "cache_misses": max(0, total_reqs - int(req_agg.get("cache_hits") or 0)),
            "fallback_requests": int(req_agg.get("fallback_requests") or 0),
            "provider_availability": provider_availability,
            "error_classification": err_rows,
        }

    # ── Milestone 7: Model Evaluation Datasets & Benchmark Runs ──

    def list_eval_datasets(self, workspace_id: str) -> list[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM eval_datasets WHERE workspace_id = %s ORDER BY created_at DESC",
                    (workspace_id,),
                )
                return [_json_safe(dict(r)) for r in cur.fetchall()]

    def get_eval_dataset(self, workspace_id: str, dataset_id: str) -> Optional[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM eval_datasets WHERE id = %s AND workspace_id = %s",
                    (dataset_id, workspace_id),
                )
                row = cur.fetchone()
                return _json_safe(dict(row)) if row else None

    def create_eval_dataset(
        self,
        *,
        workspace_id: str,
        name: str,
        description: str = "",
        cases: list[dict[str, Any]],
        created_by: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO eval_datasets (workspace_id, name, description, cases, created_by)
                    VALUES (%s, %s, %s, %s::jsonb, %s)
                    RETURNING *
                    """,
                    (workspace_id, name.strip(), description.strip(), _json.dumps(_json_safe(cases)), created_by),
                )
                row = _json_safe(dict(cur.fetchone()))
            conn.commit()
        return row

    def delete_eval_dataset(self, workspace_id: str, dataset_id: str) -> bool:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM eval_datasets WHERE id = %s AND workspace_id = %s RETURNING id",
                    (dataset_id, workspace_id),
                )
                ok = cur.fetchone() is not None
            conn.commit()
        return ok

    def create_eval_run(
        self,
        *,
        workspace_id: str,
        dataset_id: str,
        models: list[str],
        prompt_template_id: Optional[str],
        prompt_version: Optional[int],
        baseline_run_id: Optional[str],
        regression_detected: bool,
        report: dict[str, Any],
        created_by: Optional[str] = None,
    ) -> dict[str, Any]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO eval_runs (
                        workspace_id, dataset_id, models, prompt_template_id, prompt_version,
                        baseline_run_id, regression_detected, report, created_by
                    )
                    VALUES (%s, %s, %s::jsonb, %s, %s, %s, %s, %s::jsonb, %s)
                    RETURNING *
                    """,
                    (
                        workspace_id,
                        dataset_id,
                        _json.dumps(models),
                        prompt_template_id,
                        prompt_version,
                        baseline_run_id,
                        bool(regression_detected),
                        _json.dumps(_json_safe(report)),
                        created_by,
                    ),
                )
                row = _json_safe(dict(cur.fetchone()))
            conn.commit()
        return row

    def list_eval_runs(self, workspace_id: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM eval_runs WHERE workspace_id = %s ORDER BY created_at DESC LIMIT %s",
                    (workspace_id, int(limit)),
                )
                return [_json_safe(dict(r)) for r in cur.fetchall()]

    def get_eval_run(self, workspace_id: str, run_id: str) -> Optional[dict[str, Any]]:
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM eval_runs WHERE id = %s AND workspace_id = %s",
                    (run_id, workspace_id),
                )
                row = cur.fetchone()
                return _json_safe(dict(row)) if row else None
