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
        cache_threshold: float = 0.90,
    ) -> dict[str, Any]:
        raw_key, key_hash, key_prefix = generate_api_key()
        chain_json = _json.dumps(list(fallback_chain) if fallback_chain else [])
        with self._conn_factory() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO tenants (
                        workspace_id, name, api_key_hash, key_prefix, rpm_limit, daily_budget_usd,
                        primary_model, fallback_model, fallback_chain, routing_mode, cache_threshold
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                    RETURNING id, workspace_id, name, key_prefix, rpm_limit, daily_budget_usd,
                              primary_model, fallback_model, fallback_chain, routing_mode,
                              cache_threshold, is_active, created_at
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
                           t.routing_mode, t.cache_threshold, t.guardrail_policy, t.is_active,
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
        cache_threshold: Optional[float] = None,
        guardrail_policy: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        ws_filter = "AND workspace_id = %s" if workspace_id else ""
        gp_json = _json.dumps(_json_safe(guardrail_policy)) if guardrail_policy is not None else None
        chain_json = _json.dumps(list(fallback_chain)) if fallback_chain is not None else None
        params: list[Any] = [rpm_limit, daily_budget_usd, primary_model, fallback_model, chain_json, routing_mode, cache_threshold, gp_json, tenant_id]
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
                        cache_threshold = COALESCE(%s, cache_threshold),
                        guardrail_policy = COALESCE(%s::jsonb, guardrail_policy),
                        updated_at = NOW()
                    WHERE id = %s {ws_filter}
                    RETURNING id, workspace_id, name, key_prefix, rpm_limit, daily_budget_usd,
                              primary_model, fallback_model, fallback_chain, routing_mode,
                              cache_threshold, guardrail_policy, is_active, updated_at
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

