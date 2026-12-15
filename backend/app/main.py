"""FastAPI gateway entrypoint for AegisGate (Data Plane + Tenant Management)."""

from __future__ import annotations

import asyncio
import base64 as _b64
import hashlib as _hashlib
import hmac as _hmac
import ipaddress
import json as _json
import logging
import secrets as _secrets
import time
import uuid
from datetime import datetime
from typing import Any, Literal, Optional

import psycopg
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.auth import (
    AuthContext,
    create_access_token,
    get_current_auth,
    hash_password,
    require_roles,
    verify_password,
)

from app.config import get_settings
from app.db import check_db_health, check_redis_health, ensure_schema
from app.finops_agent import AnalyzeRequest, ApproveRecommendationRequest, FinOpsRunner
from app.guardrails import inspect_and_sanitize
from app.metrics import (
    ACTIVE_REQUESTS_GAUGE,
    BUDGET_REJECTIONS_TOTAL,
    CACHE_HITS_TOTAL,
    FALLBACKS_TOTAL,
    GUARDRAIL_EVENTS_TOTAL,
    REQUEST_LATENCY_MS,
    REQUESTS_TOTAL,
    metrics_payload,
    record_request_metric,
    record_tokens_and_cost_metric,
)
from app.model_registry import PRICING_VERSION, resolve_model_spec, validate_model_request
from app.pricing import calculate_cost_usd, estimate_tokens, list_model_catalog
from app.providers import NonRetryableProviderError, ProviderRouter, ProviderUnavailableError
from app.rate_limiter import RateLimiterUnavailableError, SlidingWindowRateLimiter
from app.semantic_cache import SemanticCache
from app.sweeper import run_sweeper_loop
from app.tenants_repo import TenantRepository
from app.url_guard import validate_provider_base_url

settings = get_settings()
logger = logging.getLogger("aegisgate.api")

app = FastAPI(
    title="AegisGate — LLM Gateway & FinOps Agent",
    description="OpenAI-compatible multi-provider LLM gateway with guardrails, semantic cache, and LangGraph FinOps.",
    version="0.1.0",
)

_cors_origins = [o.strip() for o in settings.cors_origins.split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key"],
)


class CreateTenantRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    rpm_limit: int = Field(default=60, ge=1, le=10000)
    daily_budget_usd: float = Field(default=10.0, ge=0.01, le=10000.0)
    primary_model: str = Field(default="openai/gpt-oss-120b")
    fallback_model: str = Field(default="openai/gpt-oss-20b")
    fallback_chain: Optional[list[str]] = None
    routing_mode: Literal["auto", "quality", "cost"] = "auto"
    cache_threshold: float = Field(default=0.90, ge=0.5, le=0.99)


class UpdateTenantRequest(BaseModel):
    rpm_limit: Optional[int] = Field(default=None, ge=1, le=10000)
    daily_budget_usd: Optional[float] = Field(default=None, ge=0.01, le=10000.0)
    primary_model: Optional[str] = None
    fallback_model: Optional[str] = None
    fallback_chain: Optional[list[str]] = None
    routing_mode: Optional[Literal["auto", "quality", "cost"]] = None
    cache_threshold: Optional[float] = Field(default=None, ge=0.5, le=0.99)
    guardrail_policy: Optional[dict[str, Any]] = None


class ChatMessage(BaseModel):
    role: Literal["system", "user", "assistant"]
    content: str = Field(..., min_length=1, max_length=100000)


class ChatCompletionRequest(BaseModel):
    model: str = "auto"
    messages: list[ChatMessage] = Field(..., min_length=1)
    temperature: float = Field(default=0.2, ge=0.0, le=2.0)
    max_tokens: int = Field(default=512, ge=1, le=1000000)
    top_p: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    stop: Optional[Any] = None
    presence_penalty: Optional[float] = Field(default=None, ge=-2.0, le=2.0)
    frequency_penalty: Optional[float] = Field(default=None, ge=-2.0, le=2.0)
    user: Optional[str] = None
    stream: bool = False
    bypass_cache: bool = False


class ProviderCredentialRequest(BaseModel):
    provider: Literal["groq", "openai", "ollama"]
    api_key: str = Field(default="", max_length=512)
    base_url: str = Field(default="", max_length=512)
    is_enabled: bool = True


@app.exception_handler(psycopg.DataError)
async def invalid_input_handler(request: Request, exc: psycopg.DataError):
    # e.g. a malformed UUID in a path or query parameter
    return JSONResponse(status_code=400, content={"detail": "Invalid identifier or value"})


_repo: Optional[TenantRepository] = None
_router: Optional[ProviderRouter] = None
_limiter: Optional[SlidingWindowRateLimiter] = None
_cache: Optional[SemanticCache] = None
_finops: Optional[FinOpsRunner] = None


def get_repo() -> TenantRepository:
    global _repo
    if _repo is None:
        _repo = TenantRepository()
    return _repo


def get_router() -> ProviderRouter:
    global _router
    if _router is None:
        _router = ProviderRouter(settings=settings)
    return _router


def get_rate_limiter() -> SlidingWindowRateLimiter:
    global _limiter
    if _limiter is None:
        fail_open = settings.rate_limit_fail_open and settings.app_env.strip().lower() not in ("production", "prod", "staging")
        _limiter = SlidingWindowRateLimiter(redis_url=settings.redis_url, fail_open=fail_open)
    return _limiter


def get_semantic_cache() -> SemanticCache:
    global _cache
    if _cache is None:
        allow_local = settings.cache_allow_local_fallback and settings.app_env.strip().lower() not in (
            "production", "prod", "staging"
        )
        _cache = SemanticCache(
            redis_url=settings.redis_url,
            allow_local_fallback=allow_local,
            similarity_enabled=settings.cache_similarity_enabled,
            hash_prompts_only=settings.cache_hash_prompts_only,
        )
    return _cache


def get_finops_runner() -> FinOpsRunner:
    global _finops
    if _finops is None:
        _finops = FinOpsRunner(repo=get_repo(), router=get_router(), settings=settings)
    return _finops


@app.on_event("startup")
async def on_startup() -> None:
    settings.validate_security_config()
    try:
        ensure_schema()
        asyncio.get_running_loop().create_task(run_sweeper_loop(get_repo(), interval_seconds=60, stale_seconds=300))
    except Exception as exc:
        logger.error("Database migration failed on startup: %s", exc)
        if settings.is_production():
            raise RuntimeError(f"FATAL: Database migration failed on startup: {exc}") from exc


@app.get("/health")
async def health():
    return {"status": "ok", "service": "aegisgate", "version": "0.1.0"}


@app.get("/ready")
async def ready():
    db_ok, db_detail = check_db_health()
    redis_ok, redis_detail = check_redis_health()
    if not db_ok or not redis_ok:
        # Connection errors can contain hostnames and usernames: log them, do not return them.
        logger.warning("Readiness check failed: database=%s redis=%s", db_detail, redis_detail)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={
                "status": "not_ready",
                "database": "connected" if db_ok else "unavailable",
                "redis": "connected" if redis_ok else "unavailable",
            },
        )
    return {"status": "ready", "database": db_detail, "redis": redis_detail}


class RegisterRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=8, max_length=128)
    full_name: str = Field(default="", max_length=160)
    workspace_name: str = Field(default="", max_length=160)


class LoginRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)
    password: str = Field(..., min_length=1, max_length=128)
    workspace_id: Optional[str] = None


class CreateApiKeyRequest(BaseModel):
    tenant_id: str
    name: str = Field(..., min_length=2, max_length=120)
    scopes: list[str] = Field(default_factory=lambda: ["chat:completions"])
    expires_at: Optional[datetime] = None


class AddMemberRequest(BaseModel):
    email: str = Field(..., min_length=5, max_length=255)
    role: Literal["owner", "admin", "developer"] = "developer"


def _assert_tenant_access(tenant_id: Optional[str], auth: AuthContext) -> None:
    if tenant_id and not get_repo().get_tenant(tenant_id, workspace_id=auth.workspace_id):
        raise HTTPException(status_code=403, detail="Tenant does not belong to your workspace")


def _is_trusted_proxy(ip_str: str) -> bool:
    if not ip_str:
        return False
    try:
        addr = ipaddress.ip_address(ip_str.strip())
    except ValueError:
        return False
    raw = (settings.trusted_proxies or "").strip()
    if not raw:
        return False
    for entry in raw.split(","):
        token = entry.strip()
        if not token:
            continue
        try:
            net = ipaddress.ip_network(token, strict=False)
            if addr in net:
                return True
        except ValueError:
            continue
    return False


def _extract_client_ip(request: Request) -> str:
    peer = request.client.host if request.client else ""
    if peer and _is_trusted_proxy(peer):
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            chain = [p.strip() for p in xff.split(",") if p.strip()]
            for hop in reversed(chain):
                if not _is_trusted_proxy(hop):
                    return hop
            if chain:
                return chain[0]
    return peer or "unknown"


def _enforce_auth_rate_limit(request: Request, bucket: str, limit: int, email: Optional[str] = None) -> None:
    ip = _extract_client_ip(request)
    limiter = get_rate_limiter()
    try:
        allowed, _, retry_after = limiter.check_and_consume_with_retry(f"auth:{bucket}:ip:{ip}", limit)
        if allowed and email:
            acct_hash = _hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:32]
            allowed, _, retry_after = limiter.check_and_consume_with_retry(
                f"auth:{bucket}:acct:{acct_hash}", limit
            )
    except RateLimiterUnavailableError as exc:
        raise HTTPException(status_code=503, detail="Authentication throttling service unavailable") from exc
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many authentication attempts; please wait before retrying.",
            headers={"Retry-After": str(max(1, retry_after))},
        )


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key="aegis_session",
        value=token,
        httponly=True,
        samesite="lax",
        secure=settings.app_env.strip().lower() in ("production", "prod", "staging"),
        max_age=settings.access_token_ttl_seconds,
        path="/",
    )


@app.post("/api/auth/register", status_code=201)
async def auth_register(req: RegisterRequest, request: Request, response: Response):
    _enforce_auth_rate_limit(request, "register", 10, email=req.email)
    repo = get_repo()
    if repo.get_user_by_email(req.email):
        raise HTTPException(status_code=409, detail="Email is already registered")
    pw_hash = hash_password(req.password)
    created = repo.create_user_and_workspace(
        email=req.email,
        full_name=req.full_name,
        password_hash=pw_hash,
        workspace_name=req.workspace_name,
    )
    user = created["user"]
    ws = created["workspace"]
    repo.record_admin_audit(
        workspace_id=str(ws["id"]),
        actor_user_id=str(user["id"]),
        actor_email=str(user["email"]),
        action="user.registered",
        resource_type="workspace",
        resource_id=str(ws["id"]),
        details={"workspace_name": ws["name"]},
    )
    token = create_access_token(
        user_id=str(user["id"]),
        email=str(user["email"]),
        workspace_id=str(ws["id"]),
        role="owner",
    )
    _set_session_cookie(response, token)
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": user,
        "workspace": ws,
        "role": "owner",
    }


@app.post("/api/auth/login")
async def auth_login(req: LoginRequest, request: Request, response: Response):
    _enforce_auth_rate_limit(request, "login", 15, email=req.email)
    repo = get_repo()
    user = repo.get_user_by_email(req.email)
    if not user or not verify_password(req.password, str(user.get("password_hash") or "")):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if not user.get("is_active", True):
        raise HTTPException(status_code=403, detail="Account is disabled")

    workspaces = repo.list_user_workspaces(str(user["id"]))
    if not workspaces:
        raise HTTPException(status_code=403, detail="User has no workspace memberships")

    chosen = workspaces[0]
    if req.workspace_id:
        match = next((w for w in workspaces if str(w["id"]) == req.workspace_id), None)
        if not match:
            raise HTTPException(status_code=403, detail="Access denied for requested workspace")
        chosen = match

    token = create_access_token(
        user_id=str(user["id"]),
        email=str(user["email"]),
        workspace_id=str(chosen["id"]),
        role=str(chosen["role"]),
    )
    _set_session_cookie(response, token)
    safe_user = {k: v for k, v in user.items() if k != "password_hash"}
    return {
        "access_token": token,
        "token_type": "bearer",
        "user": safe_user,
        "workspace": chosen,
        "workspaces": workspaces,
        "role": chosen["role"],
    }


@app.post("/api/auth/logout")
async def auth_logout(response: Response, auth: AuthContext = Depends(get_current_auth)):
    get_repo().revoke_token(jti=auth.token_jti, user_id=auth.user_id, exp_ts=auth.token_exp)
    response.delete_cookie(key="aegis_session", path="/")
    return {"status": "logged_out"}


@app.get("/api/auth/me")
async def auth_me(auth: AuthContext = Depends(get_current_auth)):
    workspaces = get_repo().list_user_workspaces(auth.user_id)
    return {
        "user": {"id": auth.user_id, "email": auth.email, "full_name": auth.full_name},
        "workspace": {"id": auth.workspace_id, "name": auth.workspace_name},
        "role": auth.role,
        "workspaces": workspaces,
    }


@app.post("/api/tenants", status_code=201)
async def create_tenant(req: CreateTenantRequest, auth: AuthContext = Depends(require_roles("owner", "admin"))):
    repo = get_repo()
    try:
        res = repo.create_tenant(workspace_id=auth.workspace_id, created_by=auth.user_id, **req.model_dump())
        repo.record_admin_audit(
            workspace_id=auth.workspace_id,
            actor_user_id=auth.user_id,
            actor_email=auth.email,
            action="tenant.created",
            resource_type="tenant",
            resource_id=str(res["tenant"]["id"]),
            details={"name": req.name, "routing_mode": req.routing_mode},
        )
        return res
    except Exception as exc:
        if "unique" in str(exc).lower():
            raise HTTPException(status_code=409, detail="Tenant name already exists") from exc
        logger.exception("Failed to create tenant")
        raise HTTPException(status_code=500, detail="Failed to create tenant") from exc


@app.get("/api/tenants")
async def list_tenants(auth: AuthContext = Depends(get_current_auth)):
    rows = get_repo().list_tenants(workspace_id=auth.workspace_id)
    return {"count": len(rows), "tenants": rows}


@app.patch("/api/tenants/{tenant_id}")
async def update_tenant(
    tenant_id: str, req: UpdateTenantRequest, auth: AuthContext = Depends(require_roles("owner", "admin"))
):
    repo = get_repo()
    updated = repo.update_tenant_policy(tenant_id, workspace_id=auth.workspace_id, **req.model_dump())
    if not updated:
        raise HTTPException(status_code=404, detail="Tenant not found in your workspace")
    repo.record_admin_audit(
        workspace_id=auth.workspace_id,
        actor_user_id=auth.user_id,
        actor_email=auth.email,
        action="tenant.policy_updated",
        resource_type="tenant",
        resource_id=tenant_id,
        details=req.model_dump(exclude_none=True),
    )
    return {"tenant": updated}


@app.delete("/api/tenants/{tenant_id}")
async def delete_tenant(tenant_id: str, auth: AuthContext = Depends(require_roles("owner", "admin"))):
    repo = get_repo()
    deleted = repo.delete_tenant(tenant_id, workspace_id=auth.workspace_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Tenant not found in your workspace")
    repo.record_admin_audit(
        workspace_id=auth.workspace_id,
        actor_user_id=auth.user_id,
        actor_email=auth.email,
        action="tenant.deleted",
        resource_type="tenant",
        resource_id=tenant_id,
    )
    return {"status": "deleted", "tenant_id": tenant_id}


@app.get("/api/keys")
async def list_keys(auth: AuthContext = Depends(get_current_auth)):
    rows = get_repo().list_api_keys(workspace_id=auth.workspace_id)
    return {"count": len(rows), "keys": rows}


@app.post("/api/keys", status_code=201)
async def create_key(req: CreateApiKeyRequest, auth: AuthContext = Depends(require_roles("owner", "admin"))):
    _assert_tenant_access(req.tenant_id, auth)
    repo = get_repo()
    res = repo.create_api_key(
        workspace_id=auth.workspace_id,
        tenant_id=req.tenant_id,
        name=req.name,
        scopes=req.scopes,
        expires_at=req.expires_at,
        created_by=auth.user_id,
    )
    repo.record_admin_audit(
        workspace_id=auth.workspace_id,
        actor_user_id=auth.user_id,
        actor_email=auth.email,
        action="api_key.created",
        resource_type="api_key",
        resource_id=str(res["api_key"]["id"]),
        details={"tenant_id": req.tenant_id, "name": req.name, "scopes": req.scopes},
    )
    return res


@app.post("/api/keys/{key_id}/rotate")
async def rotate_key(key_id: str, auth: AuthContext = Depends(require_roles("owner", "admin"))):
    repo = get_repo()
    res = repo.rotate_api_key(key_id=key_id, workspace_id=auth.workspace_id, created_by=auth.user_id)
    if not res:
        raise HTTPException(status_code=404, detail="Active API key not found in your workspace")
    repo.record_admin_audit(
        workspace_id=auth.workspace_id,
        actor_user_id=auth.user_id,
        actor_email=auth.email,
        action="api_key.rotated",
        resource_type="api_key",
        resource_id=key_id,
        details={"new_key_id": str(res["api_key"]["id"])},
    )
    return res


@app.delete("/api/keys/{key_id}")
async def revoke_key(key_id: str, auth: AuthContext = Depends(require_roles("owner", "admin"))):
    repo = get_repo()
    ok = repo.revoke_api_key(key_id=key_id, workspace_id=auth.workspace_id)
    if not ok:
        raise HTTPException(status_code=404, detail="API key not found in your workspace")
    repo.record_admin_audit(
        workspace_id=auth.workspace_id,
        actor_user_id=auth.user_id,
        actor_email=auth.email,
        action="api_key.revoked",
        resource_type="api_key",
        resource_id=key_id,
    )
    return {"status": "revoked", "key_id": key_id}


@app.get("/api/audit-logs")
async def list_audit_logs(limit: int = Query(default=50, ge=1, le=200), auth: AuthContext = Depends(get_current_auth)):
    rows = get_repo().list_admin_audit_logs(workspace_id=auth.workspace_id, limit=limit)
    return {"count": len(rows), "logs": rows}


@app.get("/api/team/members")
async def list_team_members(auth: AuthContext = Depends(get_current_auth)):
    rows = get_repo().list_workspace_members(workspace_id=auth.workspace_id)
    return {"count": len(rows), "members": rows}


@app.post("/api/team/members", status_code=201)
async def add_team_member(req: AddMemberRequest, auth: AuthContext = Depends(require_roles("owner"))):
    repo = get_repo()
    target = repo.get_user_by_email(req.email)
    if not target:
        raise HTTPException(status_code=404, detail="User email not found; user must register first")
    try:
        member = repo.add_workspace_member(workspace_id=auth.workspace_id, user_id=str(target["id"]), role=req.role)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    repo.record_admin_audit(
        workspace_id=auth.workspace_id,
        actor_user_id=auth.user_id,
        actor_email=auth.email,
        action="team.member_updated",
        resource_type="membership",
        resource_id=str(target["id"]),
        details={"email": req.email, "role": req.role},
    )
    return member


@app.delete("/api/team/members/{user_id}")
async def remove_team_member(user_id: str, auth: AuthContext = Depends(require_roles("owner"))):
    repo = get_repo()
    outcome = repo.remove_workspace_member(workspace_id=auth.workspace_id, user_id=user_id)
    if outcome == "not_found":
        raise HTTPException(status_code=404, detail="Member not found in this workspace")
    if outcome == "last_owner":
        raise HTTPException(status_code=400, detail="Cannot remove the last owner of the workspace")
    repo.record_admin_audit(
        workspace_id=auth.workspace_id,
        actor_user_id=auth.user_id,
        actor_email=auth.email,
        action="team.member_removed",
        resource_type="membership",
        resource_id=user_id,
    )
    return {"status": "removed", "user_id": user_id}


def _extract_api_key(authorization: Optional[str], x_api_key: Optional[str]) -> str:
    if x_api_key:
        return x_api_key.strip()
    if authorization and authorization.lower().startswith("bearer "):
        return authorization[7:].strip()
    return ""


def _sse_stream_response(text: str, model_used: str) -> StreamingResponse:
    cmpl_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
    created_ts = int(time.time())

    async def _sse_gen():
        words = text.split(" ")
        for i, word in enumerate(words):
            piece = word if i == len(words) - 1 else word + " "
            chunk = {
                "id": cmpl_id,
                "object": "chat.completion.chunk",
                "created": created_ts,
                "model": model_used,
                "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
            }
            yield f"data: {_json.dumps(chunk)}\n\n"
        end_chunk = {
            "id": cmpl_id,
            "object": "chat.completion.chunk",
            "created": created_ts,
            "model": model_used,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        }
        yield f"data: {_json.dumps(end_chunk)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(_sse_gen(), media_type="text/event-stream")


def _cred_aes_key() -> bytes:
    return _hashlib.sha256(settings.credential_encryption_key.encode("utf-8")).digest()


def _encrypt_secret(plaintext: str) -> str:
    if not plaintext:
        return ""
    nonce = _secrets.token_bytes(12)
    ct = AESGCM(_cred_aes_key()).encrypt(nonce, plaintext.encode("utf-8"), b"aegisgate-provider-v1")
    return f"aesgcm:v1:{_b64.urlsafe_b64encode(nonce + ct).decode('ascii')}"


def _decrypt_secret(token: str) -> str:
    if not token or not token.startswith("aesgcm:v1:"):
        return ""
    blob = _b64.urlsafe_b64decode(token[len("aesgcm:v1:"):].encode("ascii"))
    nonce, ct = blob[:12], blob[12:]
    return AESGCM(_cred_aes_key()).decrypt(nonce, ct, b"aegisgate-provider-v1").decode("utf-8")


def _workspace_provider_overrides(repo: TenantRepository, workspace_id: Optional[str]) -> dict[str, dict[str, Any]]:
    if not workspace_id or not hasattr(repo, "list_workspace_providers"):
        return {}
    rows = repo.list_workspace_providers(workspace_id, include_secrets=True)
    out: dict[str, dict[str, Any]] = {}
    for r in rows:
        prov = str(r["provider"])
        if not r.get("is_enabled", True):
            out[prov] = {"disabled": True}
            continue
        out[prov] = {
            "api_key": _decrypt_secret(str(r.get("api_key_enc") or "")),
            "base_url": str(r.get("base_url") or ""),
        }
    return out


@app.get("/v1/models")
async def list_v1_models():
    return {
        "object": "list",
        "data": [
            {"id": m["id"], "object": "model", "owned_by": m["provider"]}
            for m in list_model_catalog()
        ],
    }


@app.get("/api/models/catalog")
async def models_catalog(auth: AuthContext = Depends(get_current_auth)):
    return {"models": list_model_catalog()}


@app.get("/api/providers/credentials")
async def list_provider_credentials(auth: AuthContext = Depends(get_current_auth)):
    rows = get_repo().list_workspace_providers(auth.workspace_id, include_secrets=False)
    return {"count": len(rows), "providers": rows}


@app.post("/api/providers/credentials")
async def upsert_provider_credential(
    req: ProviderCredentialRequest,
    auth: AuthContext = Depends(require_roles("owner", "admin")),
):
    base_url = req.base_url.strip()
    if base_url:
        try:
            validate_provider_base_url(base_url, allow_private=settings.private_provider_urls_allowed())
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    raw = req.api_key.strip()
    hint = f"{raw[:4]}...{raw[-4:]}" if len(raw) >= 10 else ("configured" if raw else "")
    saved = get_repo().upsert_workspace_provider(
        workspace_id=auth.workspace_id,
        provider=req.provider,
        api_key_enc=_encrypt_secret(raw) if raw else "",
        key_hint=hint,
        base_url=req.base_url.strip(),
        is_enabled=req.is_enabled,
    )
    get_repo().record_admin_audit(
        workspace_id=auth.workspace_id,
        actor_user_id=auth.user_id,
        actor_email=auth.email,
        action="provider.credential_updated",
        resource_type="provider",
        resource_id=req.provider,
        details={"provider": req.provider, "is_enabled": req.is_enabled, "has_base_url": bool(req.base_url.strip())},
    )
    return saved


@app.post("/v1/chat/completions")
async def chat_completions(
    req: ChatCompletionRequest,
    authorization: Optional[str] = Header(default=None),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
):
    raw_key = _extract_api_key(authorization, x_api_key)
    repo = get_repo()
    tenant = repo.authenticate_key(raw_key)
    if not tenant:
        raise HTTPException(status_code=401, detail="Invalid or missing AegisGate API key")

    key_scopes = tenant.get("key_scopes")
    if key_scopes is not None and "chat:completions" not in key_scopes and "*" not in key_scopes:
        raise HTTPException(status_code=403, detail="API key lacks required 'chat:completions' scope")

    tid = str(tenant["id"])

    # 1. Atomic Sliding-window RPM rate limit
    try:
        allowed, rpm_count, retry_after = get_rate_limiter().check_and_consume_with_retry(
            tid, int(tenant.get("rpm_limit") or 60)
        )
    except RateLimiterUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded ({rpm_count}/{tenant.get('rpm_limit')} RPM)",
            headers={"Retry-After": str(max(1, retry_after))},
        )

    # 2. Fast daily USD budget pre-check (atomic reservation happens right before upstream call)
    daily_spend = repo.get_daily_spend(tid)
    if daily_spend >= float(tenant["daily_budget_usd"]):
        BUDGET_REJECTIONS_TOTAL.labels(reason="daily_budget").inc()
        raise HTTPException(status_code=429, detail="Tenant daily USD budget exceeded")

    # 3. Security Guardrails (configurable prompt injection block + PII/secret redaction)
    g_policy = tenant.get("guardrail_policy") or {}
    log_preview = bool(g_policy.get("log_prompt_preview", True))
    messages_dicts = [m.model_dump() for m in req.messages]
    guard = inspect_and_sanitize(messages_dicts, policy=g_policy)
    if guard.blocked:
        repo.record_guardrail_event(
            tenant_id=tid,
            rule_name=guard.rule_triggered,
            severity="critical",
            blocked=True,
            redacted_preview=guard.redacted_preview,
        )
        GUARDRAIL_EVENTS_TOTAL.labels(action="blocked").inc()
        record_request_metric("aegis-guardrail", "guardrail", "blocked")
        repo.record_request(
            tenant_id=tid,
            model_requested=req.model,
            model_used="guardrail",
            provider="aegis-guardrail",
            cache_hit=False,
            guardrail_status="blocked",
            prompt_tokens=0,
            completion_tokens=0,
            cost_usd=0.0,
            latency_ms=1.0,
            status="blocked",
            error_message=guard.reason,
            prompt_preview=guard.redacted_preview,
        )
        raise HTTPException(status_code=400, detail={"error": guard.reason, "rule": guard.rule_triggered})

    if guard.redactions:
        GUARDRAIL_EVENTS_TOTAL.labels(action="redacted").inc()
        repo.record_guardrail_event(
            tenant_id=tid,
            rule_name=guard.rule_triggered,
            severity="medium",
            blocked=False,
            redacted_preview=guard.redacted_preview,
        )

    sanitized_messages = guard.sanitized_messages
    raw_preview = next((m["content"] for m in reversed(sanitized_messages) if m["role"] == "user"), "")
    cache_prompt = raw_preview
    prompt_preview = raw_preview if log_preview else "[PREVIEW_DISABLED_BY_POLICY]"

    extra_params = {
        "top_p": req.top_p,
        "stop": req.stop,
        "presence_penalty": req.presence_penalty,
        "frequency_penalty": req.frequency_penalty,
    }

    # A policy change (e.g. an approved FinOps recommendation) must not serve answers
    # produced under the previous model selection.
    cache_params = {**extra_params, "policy_models": [tenant.get("primary_model"), tenant.get("fallback_model")]}

    # 4. Canonical + Scoped Redis Semantic Cache lookup (independent of log_preview)
    cache = get_semantic_cache()
    threshold = float(tenant.get("cache_threshold") or 0.90)
    routing_mode = str(tenant.get("routing_mode") or "auto")
    if not req.bypass_cache and req.temperature <= 0.4 and cache_prompt:
        t_cache = time.perf_counter()
        hit = cache.lookup(
            tid,
            cache_prompt,
            threshold=threshold,
            messages=sanitized_messages,
            model=req.model,
            temperature=req.temperature,
            max_tokens=req.max_tokens,
            routing_mode=routing_mode,
            extra_params=cache_params,
        )
        if hit is not None:
            cache_ms = round((time.perf_counter() - t_cache) * 1000, 2)
            CACHE_HITS_TOTAL.inc()
            record_request_metric("semantic-cache", str(hit["model_used"]), "success")
            REQUEST_LATENCY_MS.observe(cache_ms)
            repo.record_request(
                tenant_id=tid,
                model_requested=req.model,
                model_used=hit["model_used"],
                provider="semantic-cache",
                cache_hit=True,
                guardrail_status=guard.guardrail_status,
                prompt_tokens=int(hit.get("prompt_tokens") or 0),
                completion_tokens=int(hit.get("completion_tokens") or 0),
                cost_usd=0.0,
                latency_ms=cache_ms,
                status="success",
                prompt_preview=prompt_preview,
            )
            if req.stream:
                return _sse_stream_response(str(hit["response_text"]), str(hit["model_used"]))
            return {
                "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": hit["model_used"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": hit["response_text"]},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": int(hit.get("prompt_tokens") or 0),
                    "completion_tokens": int(hit.get("completion_tokens") or 0),
                    "total_tokens": int(hit.get("prompt_tokens") or 0) + int(hit.get("completion_tokens") or 0),
                },
                "aegis": {
                    "tenant": tenant["name"],
                    "provider": "semantic-cache",
                    "cost_usd": 0.0,
                    "cost_saved_usd": hit.get("cost_saved_usd", 0.0),
                    "latency_ms": cache_ms,
                    "cache_hit": True,
                    "cache_similarity": hit["similarity"],
                    "fallback_triggered": False,
                    "guardrail_status": guard.guardrail_status,
                    "redactions": guard.redactions,
                },
            }

    ws_id = str(tenant.get("workspace_id") or "")
    provider_overrides = _workspace_provider_overrides(repo, ws_id or None)

    # 5. Model registry & parameter/context validation before reservation or upstream calls
    est_prompt_tokens = estimate_tokens("\n".join(str(m.get("content", "")) for m in sanitized_messages))
    try:
        explicit_spec = validate_model_request(
            requested_model=req.model,
            est_prompt_tokens=est_prompt_tokens,
            max_tokens=req.max_tokens,
            stream=req.stream,
            extra_params=extra_params,
            tenant=tenant,
            provider_overrides=provider_overrides,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # 6. Atomic daily budget reservation before upstream call (worst-case max_tokens)
    # Reserve for the most expensive model that could end up serving this request (incl. fallback).
    candidates = {str(tenant.get("primary_model") or ""), str(tenant.get("fallback_model") or "")}
    for m in (tenant.get("fallback_chain") or []):
        if m:
            candidates.add(str(m))
    if req.model != "auto":
        candidates.add(req.model)
    valid_costs = [
        calculate_cost_usd(m, est_prompt_tokens, req.max_tokens)
        for m in candidates
        if m and resolve_model_spec(m, tenant=tenant, provider_overrides=provider_overrides) is not None
    ]
    est_cost = max(valid_costs) if valid_costs else 0.0
    reservation_id = repo.reserve_daily_budget(tid, est_cost)
    if reservation_id is None:
        BUDGET_REJECTIONS_TOTAL.labels(reason="concurrent_reservation").inc()
        raise HTTPException(status_code=429, detail="Tenant daily USD budget exceeded (concurrent reservation limit)")

    request_id = f"req_{uuid.uuid4().hex}"
    router_inst = get_router()
    if hasattr(router_inst, "select_candidate_models"):
        _, routing_reason = router_inst.select_candidate_models(
            tenant=tenant,
            requested_model=req.model,
            prompt_text=raw_preview,
        )
    else:
        routing_reason = f"explicit:{req.model}" if req.model != "auto" else "policy:auto"
    price_known = bool(explicit_spec.price_known) if explicit_spec else True
    if hasattr(repo, "create_gateway_request"):
        repo.create_gateway_request(
            request_id=request_id,
            tenant_id=tid,
            model_requested=req.model,
            guardrail_status=guard.guardrail_status,
            prompt_preview=prompt_preview,
            routing_reason=routing_reason,
            estimated_cost_usd=est_cost,
            pricing_version=PRICING_VERSION,
            price_known=price_known,
            reservation_id=reservation_id,
        )
    if hasattr(repo, "mark_request_submitted"):
        repo.mark_request_submitted(request_id)

    def _finish_request(
        *,
        lifecycle_state: str,
        model_used: str,
        provider: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        cost_source: str,
        price_known_val: bool,
        possible_duplicate: bool,
        fallback_reason: str,
        latency_ms: float,
        status_val: str,
        error_message: Optional[str],
        usage_estimated: bool,
        attempts: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        if hasattr(repo, "finalize_gateway_request"):
            repo.finalize_gateway_request(
                request_id=request_id,
                lifecycle_state=lifecycle_state,
                model_used=model_used,
                provider=provider,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost_usd,
                cost_source=cost_source,
                pricing_version=PRICING_VERSION,
                price_known=price_known_val,
                possible_duplicate=possible_duplicate,
                fallback_reason=fallback_reason,
                latency_ms=latency_ms,
                status=status_val,
                error_message=error_message,
                usage_estimated=usage_estimated,
            )
        else:
            repo.record_request(
                tenant_id=tid,
                model_requested=req.model,
                model_used=model_used,
                provider=provider,
                cache_hit=False,
                guardrail_status=guard.guardrail_status,
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                cost_usd=cost_usd,
                latency_ms=latency_ms,
                status=status_val,
                error_message=error_message,
                prompt_preview=prompt_preview,
                usage_estimated=usage_estimated,
            )
        if attempts and hasattr(repo, "record_gateway_attempts"):
            repo.record_gateway_attempts(request_id, tid, attempts)

    if req.stream:
        try:
            t_s = time.perf_counter()
            model_used, prov_used, fb_triggered, token_iter = await get_router().stream_with_fallback(
                tenant=tenant,
                requested_model=req.model,
                messages=sanitized_messages,
                temperature=req.temperature,
                max_tokens=req.max_tokens,
                extra_params=extra_params,
                provider_overrides=provider_overrides,
                workspace_id=ws_id or None,
            )
        except Exception as exc:
            repo.release_budget_reservation(reservation_id)
            if isinstance(exc, NonRetryableProviderError):
                code, detail = 400, str(exc)
            elif isinstance(exc, ProviderUnavailableError):
                code, detail = 503, str(exc)
            else:
                logger.exception("Streaming request failed")
                code, detail = 502, "Upstream provider error"
            _finish_request(
                lifecycle_state="failed",
                model_used="none",
                provider="none",
                prompt_tokens=0,
                completion_tokens=0,
                cost_usd=0.0,
                cost_source="estimated",
                price_known_val=price_known,
                possible_duplicate=bool(getattr(exc, "possible_duplicate", False)),
                fallback_reason="",
                latency_ms=0.0,
                status_val="error",
                error_message=detail,
                usage_estimated=False,
                attempts=getattr(exc, "attempts", None),
            )
            raise HTTPException(status_code=code, detail=detail) from exc

        cmpl_id = f"chatcmpl-{uuid.uuid4().hex[:16]}"
        created_ts = int(time.time())

        async def _live_sse():
            chunks: list[str] = []
            stream_completed = False
            stream_error: Optional[str] = None
            last_lease = time.monotonic()
            try:
                async for piece in token_iter:
                    chunks.append(piece)
                    if time.monotonic() - last_lease > 60:
                        repo.extend_budget_reservation(reservation_id)
                        last_lease = time.monotonic()
                    chunk = {
                        "id": cmpl_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": model_used,
                        "choices": [{"index": 0, "delta": {"content": piece}, "finish_reason": None}],
                    }
                    yield f"data: {_json.dumps(chunk)}\n\n"
                end_chunk = {
                    "id": cmpl_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": model_used,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                stream_completed = True
                yield f"data: {_json.dumps(end_chunk)}\n\n"
                yield "data: [DONE]\n\n"
            except Exception as exc:
                logger.warning("Upstream stream failed: %s", exc)
                stream_error = "Upstream stream failed before completion"
                yield f"data: {_json.dumps({'error': {'type': 'upstream_error', 'code': 'upstream_interrupted', 'message': stream_error, 'request_id': request_id}})}\n\n"
            finally:
                full_text = "".join(chunks)
                c_tok = estimate_tokens(full_text)
                cost = calculate_cost_usd(model_used, est_prompt_tokens, c_tok)
                lat_ms = round((time.perf_counter() - t_s) * 1000, 2)
                status_val = "success" if stream_completed else "error"
                spec_used = resolve_model_spec(model_used, tenant=tenant, provider_overrides=provider_overrides)
                _finish_request(
                    lifecycle_state="completed" if stream_completed else "failed",
                    model_used=model_used,
                    provider=prov_used,
                    prompt_tokens=est_prompt_tokens,
                    completion_tokens=c_tok,
                    cost_usd=cost,
                    cost_source="estimated",
                    price_known_val=bool(spec_used.price_known) if spec_used else (not model_used.startswith("ollama/")),
                    possible_duplicate=False,
                    fallback_reason="stream_fallback" if fb_triggered else "",
                    latency_ms=lat_ms,
                    status_val=status_val,
                    error_message=stream_error or (None if stream_completed else "Stream interrupted before completion"),
                    usage_estimated=True,
                )
                repo.reconcile_budget_reservation(reservation_id)
                record_request_metric(prov_used, model_used, status_val)
                REQUEST_LATENCY_MS.observe(lat_ms)
                if stream_completed and fb_triggered:
                    FALLBACKS_TOTAL.inc()

        return StreamingResponse(_live_sse(), media_type="text/event-stream")

    ACTIVE_REQUESTS_GAUGE.inc()
    try:
        result = await get_router().complete_with_fallback(
            tenant=tenant,
            requested_model=req.model,
            messages=sanitized_messages,
            temperature=req.temperature,
            max_tokens=req.max_tokens,
            extra_params=extra_params,
            provider_overrides=provider_overrides,
            workspace_id=ws_id or None,
        )
    except NonRetryableProviderError as exc:
        repo.release_budget_reservation(reservation_id)
        _finish_request(
            lifecycle_state="failed",
            model_used="none",
            provider="none",
            prompt_tokens=0,
            completion_tokens=0,
            cost_usd=0.0,
            cost_source="estimated",
            price_known_val=price_known,
            possible_duplicate=False,
            fallback_reason="",
            latency_ms=0.0,
            status_val="error",
            error_message=str(exc),
            usage_estimated=False,
            attempts=getattr(exc, "attempts", None),
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ProviderUnavailableError as exc:
        repo.release_budget_reservation(reservation_id)
        _finish_request(
            lifecycle_state="failed",
            model_used="none",
            provider="none",
            prompt_tokens=0,
            completion_tokens=0,
            cost_usd=0.0,
            cost_source="estimated",
            price_known_val=price_known,
            possible_duplicate=bool(getattr(exc, "possible_duplicate", False)),
            fallback_reason="",
            latency_ms=0.0,
            status_val="error",
            error_message=str(exc),
            usage_estimated=False,
            attempts=getattr(exc, "attempts", None),
        )
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        repo.release_budget_reservation(reservation_id)
        _finish_request(
            lifecycle_state="failed",
            model_used="none",
            provider="none",
            prompt_tokens=0,
            completion_tokens=0,
            cost_usd=0.0,
            cost_source="estimated",
            price_known_val=price_known,
            possible_duplicate=bool(getattr(exc, "possible_duplicate", False)),
            fallback_reason="",
            latency_ms=0.0,
            status_val="error",
            error_message=str(exc),
            usage_estimated=False,
            attempts=getattr(exc, "attempts", None),
        )
        logger.exception("Upstream request failed")
        raise HTTPException(status_code=502, detail="Upstream provider error") from exc
    finally:
        ACTIVE_REQUESTS_GAUGE.dec()

    if not req.bypass_cache and req.temperature <= 0.4 and cache_prompt:
        cache.store(
            tenant_id=tid,
            prompt=cache_prompt,
            response_text=result["content"],
            model_used=result["model_used"],
            provider=result["provider"],
            prompt_tokens=result["prompt_tokens"],
            completion_tokens=result["completion_tokens"],
            cost_saved_usd=result["cost_usd"],
            messages=sanitized_messages,
            model_requested=req.model,
            temperature=req.temperature,
            max_tokens=req.max_tokens,
            routing_mode=routing_mode,
            extra_params=cache_params,
            store_prompt_text=log_preview and not settings.cache_hash_prompts_only,
        )

    _finish_request(
        lifecycle_state="completed",
        model_used=result["model_used"],
        provider=result["provider"],
        prompt_tokens=result["prompt_tokens"],
        completion_tokens=result["completion_tokens"],
        cost_usd=result["cost_usd"],
        cost_source=str(result.get("cost_source", "estimated")),
        price_known_val=bool(result.get("price_known", True)),
        possible_duplicate=bool(result.get("possible_duplicate", False)),
        fallback_reason=str(result.get("fallback_reason", "")),
        latency_ms=result["latency_ms"],
        status_val="success",
        error_message=None,
        usage_estimated=bool(result.get("usage_estimated", False)),
        attempts=result.get("attempts"),
    )
    repo.reconcile_budget_reservation(reservation_id)
    record_request_metric(result["provider"], result["model_used"], "success")
    record_tokens_and_cost_metric(
        result["provider"],
        result["model_used"],
        int(result["prompt_tokens"]),
        int(result["completion_tokens"]),
        float(est_cost),
        float(result["cost_usd"]),
    )
    REQUEST_LATENCY_MS.observe(result["latency_ms"])
    if result.get("fallback_triggered"):
        FALLBACKS_TOTAL.inc()

    if req.stream:
        return _sse_stream_response(str(result["content"]), str(result["model_used"]))

    return {
        "id": f"chatcmpl-{uuid.uuid4().hex[:16]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": result["model_used"],
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": result["content"]},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": result["prompt_tokens"],
            "completion_tokens": result["completion_tokens"],
            "total_tokens": result["prompt_tokens"] + result["completion_tokens"],
        },
        "aegis": {
            "request_id": request_id,
            "tenant": tenant["name"],
            "provider": result["provider"],
            "is_mock": bool(result.get("is_mock", False)),
            "usage_estimated": bool(result.get("usage_estimated", False)),
            "cost_usd": result["cost_usd"],
            "estimated_cost_usd": est_cost,
            "cost_source": result.get("cost_source", "estimated"),
            "pricing_version": result.get("pricing_version", PRICING_VERSION),
            "price_known": bool(result.get("price_known", True)),
            "possible_duplicate": bool(result.get("possible_duplicate", False)),
            "routing_reason": result.get("routing_reason", routing_reason),
            "fallback_reason": result.get("fallback_reason", ""),
            "latency_ms": result["latency_ms"],
            "cache_hit": False,
            "fallback_triggered": result["fallback_triggered"],
            "guardrail_status": guard.guardrail_status,
            "redactions": guard.redactions,
        },
    }


@app.get("/api/analytics/summary")
async def analytics_summary(
    tenant_id: Optional[str] = Query(default=None),
    auth: AuthContext = Depends(get_current_auth),
):
    _assert_tenant_access(tenant_id, auth)
    return get_repo().get_analytics_summary(tenant_id=tenant_id, workspace_id=auth.workspace_id)


@app.get("/api/requests/recent")
async def recent_requests(
    tenant_id: Optional[str] = Query(default=None),
    limit: int = Query(default=25, ge=1, le=100),
    auth: AuthContext = Depends(get_current_auth),
):
    _assert_tenant_access(tenant_id, auth)
    rows = get_repo().get_recent_requests(tenant_id=tenant_id, workspace_id=auth.workspace_id, limit=limit)
    return {"count": len(rows), "requests": rows}


@app.get("/metrics")
async def prometheus_metrics(
    authorization: Optional[str] = Header(default=None),
    x_metrics_token: Optional[str] = Header(default=None, alias="X-Metrics-Token"),
):
    is_prod = settings.app_env.strip().lower() in ("production", "prod", "staging")
    if is_prod or settings.metrics_token:
        ok = False
        if settings.metrics_token and x_metrics_token and _hmac.compare_digest(x_metrics_token.strip(), settings.metrics_token):
            ok = True
        elif not is_prod and authorization and authorization.lower().startswith("bearer "):
            from app.auth import decode_access_token
            decode_access_token(authorization[7:].strip())
            ok = True
        if not ok:
            raise HTTPException(status_code=401, detail="Metrics authentication required")
    data, content_type = metrics_payload()
    return Response(content=data, media_type=content_type)


@app.get("/api/guardrails/events")
async def guardrail_events(
    tenant_id: Optional[str] = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
    auth: AuthContext = Depends(get_current_auth),
):
    _assert_tenant_access(tenant_id, auth)
    rows = get_repo().list_guardrail_events(tenant_id=tenant_id, workspace_id=auth.workspace_id, limit=limit)
    return {"count": len(rows), "events": rows}


@app.get("/api/providers/health")
async def providers_health(auth: AuthContext = Depends(get_current_auth)):
    router = get_router()
    return {"circuits": router.get_health_snapshot(workspace_id=auth.workspace_id), "last_tests": router.get_last_tests(auth.workspace_id)}


@app.get("/api/mcp/tools")
async def list_mcp_tools(auth: AuthContext = Depends(get_current_auth)):
    tools = await get_finops_runner().mcp_client.list_tools()
    return {"count": len(tools), "tools": tools}


@app.post("/api/finops/analyze")
async def finops_analyze(
    req: AnalyzeRequest = AnalyzeRequest(),
    auth: AuthContext = Depends(require_roles("owner", "admin")),
):
    _assert_tenant_access(req.tenant_id, auth)
    return await get_finops_runner().analyze(tenant_id=req.tenant_id, workspace_id=auth.workspace_id)


@app.get("/api/finops/recommendations")
async def finops_list(auth: AuthContext = Depends(get_current_auth)):
    rows = get_repo().list_recommendations(workspace_id=auth.workspace_id)
    return {"count": len(rows), "recommendations": rows}


@app.post("/api/finops/recommendations/{rec_id}/approve")
async def finops_approve(
    rec_id: str,
    req: ApproveRecommendationRequest,
    auth: AuthContext = Depends(require_roles("owner", "admin")),
):
    updated = await get_finops_runner().resolve(
        rec_id,
        req,
        workspace_id=auth.workspace_id,
        actor_user_id=auth.user_id,
        actor_email=auth.email,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Recommendation not found in your workspace")
    if updated.get("stale"):
        raise HTTPException(
            status_code=409,
            detail={
                "error": "Recommendation is stale; tenant policy changed since analysis",
                "diff": updated.get("diff", {}),
            },
        )
    if updated.get("already_decided"):
        raise HTTPException(status_code=409, detail=f"Recommendation already {updated.get('status')}")
    if updated.get("target_missing"):
        raise HTTPException(status_code=409, detail="Target application no longer exists; nothing was changed")
    return updated


@app.get("/api/analytics/timeseries")
async def analytics_timeseries(
    tenant_id: Optional[str] = Query(default=None),
    window_hours: int = Query(default=24, ge=1, le=720),
    auth: AuthContext = Depends(get_current_auth),
):
    _assert_tenant_access(tenant_id, auth)
    return get_repo().get_analytics_timeseries(
        tenant_id=tenant_id,
        workspace_id=auth.workspace_id,
        window_hours=window_hours,
    )


@app.get("/api/cache/stats")
async def cache_stats(auth: AuthContext = Depends(get_current_auth)):
    summary = get_repo().get_analytics_summary(workspace_id=auth.workspace_id)
    own = [str(t["id"]) for t in get_repo().list_tenants(workspace_id=auth.workspace_id)]
    stats = get_semantic_cache().stats(tenant_ids=own)
    return {**stats, "hit_rate_pct": summary.get("cache_hit_rate_pct", 0.0), "total_requests": summary.get("total_requests", 0)}


@app.post("/api/cache/clear")
async def cache_clear(
    tenant_id: Optional[str] = Query(default=None),
    auth: AuthContext = Depends(require_roles("owner", "admin")),
):
    _assert_tenant_access(tenant_id, auth)
    repo = get_repo()
    if tenant_id:
        cleared = get_semantic_cache().clear(tenant_id=tenant_id)
    else:
        cleared = sum(get_semantic_cache().clear(tenant_id=str(t["id"])) for t in repo.list_tenants(workspace_id=auth.workspace_id))
    repo.record_admin_audit(
        workspace_id=auth.workspace_id,
        actor_user_id=auth.user_id,
        actor_email=auth.email,
        action="cache.cleared",
        resource_type="semantic_cache",
        resource_id=tenant_id or auth.workspace_id,
        details={"cleared_entries": cleared},
    )
    return {"cleared_entries": cleared, "status": "ok"}


@app.post("/api/providers/{provider}/test")
async def test_provider_connection(provider: str, auth: AuthContext = Depends(require_roles("owner", "admin"))):
    overrides = _workspace_provider_overrides(get_repo(), auth.workspace_id)
    return await get_router().test_provider_connection(
        provider, provider_overrides=overrides, workspace_id=auth.workspace_id
    )


class WorkspaceRetentionRequest(BaseModel):
    retention_enabled: bool = False
    retention_days: int = Field(default=30, ge=1, le=3650)


@app.get("/api/workspace/retention")
async def get_workspace_retention(auth: AuthContext = Depends(get_current_auth)):
    repo = get_repo()
    if hasattr(repo, "get_workspace_retention"):
        return repo.get_workspace_retention(auth.workspace_id)
    return {"retention_enabled": False, "retention_days": 30}


@app.patch("/api/workspace/retention")
async def update_workspace_retention(
    req: WorkspaceRetentionRequest,
    auth: AuthContext = Depends(require_roles("owner", "admin")),
):
    repo = get_repo()
    updated = (
        repo.update_workspace_retention(
            auth.workspace_id,
            retention_enabled=req.retention_enabled,
            retention_days=req.retention_days,
        )
        if hasattr(repo, "update_workspace_retention")
        else {"retention_enabled": req.retention_enabled, "retention_days": req.retention_days}
    )
    repo.record_admin_audit(
        workspace_id=auth.workspace_id,
        actor_user_id=auth.user_id,
        actor_email=auth.email,
        action="workspace.retention_updated",
        resource_type="workspace",
        resource_id=auth.workspace_id,
        details=updated,
    )
    return updated


@app.post("/api/privacy/purge")
async def purge_privacy_logs(
    retention_days: int = Query(default=30, ge=0, le=3650),
    scrub_previews_only: bool = Query(default=False),
    auth: AuthContext = Depends(require_roles("owner", "admin")),
):
    repo = get_repo()
    failures: list[str] = []
    res: dict[str, Any] = {"scrubbed_requests": 0, "deleted_requests": 0, "deleted_guardrail_events": 0, "cleared_cache_entries": 0}

    try:
        db_res = repo.purge_workspace_logs(
            workspace_id=auth.workspace_id,
            retention_days=retention_days,
            scrub_previews_only=scrub_previews_only,
        )
        res.update(db_res)
    except Exception as exc:
        logger.warning("Database purge step failed: %s", exc)
        failures.append(f"db_purge_failed: {exc}")

    try:
        cache = get_semantic_cache()
        tenants = repo.list_tenants(workspace_id=auth.workspace_id)
        cleared_cache = sum(cache.clear(tenant_id=str(t["id"])) for t in tenants)
        res["cleared_cache_entries"] = cleared_cache
    except Exception as exc:
        logger.warning("Cache purge step failed: %s", exc)
        failures.append(f"cache_clear_failed: {exc}")

    repo.record_admin_audit(
        workspace_id=auth.workspace_id,
        actor_user_id=auth.user_id,
        actor_email=auth.email,
        action="privacy.logs_purged",
        resource_type="gateway_requests",
        resource_id=auth.workspace_id,
        details={"retention_days": retention_days, "scrub_previews_only": scrub_previews_only, "failures": failures, **res},
    )
    if failures:
        return JSONResponse(
            status_code=207,
            content={"status": "partial_failure", "failures": failures, **res},
        )
    return {"status": "ok", "failures": [], **res}


@app.get("/api/alerts")
async def list_alerts(auth: AuthContext = Depends(get_current_auth)):
    repo = get_repo()
    alerts: list[dict] = []
    for c in get_router().get_health_snapshot(workspace_id=auth.workspace_id):
        if c["circuit_state"] != "CLOSED":
            alerts.append({
                "id": f"circuit-{c['target']}",
                "type": "provider_unavailable",
                "severity": "critical",
                "title": f"Circuit Breaker {c['circuit_state']} on {c['target']}",
                "detail": f"{c['failures']} consecutive failures detected; traffic failing over automatically.",
            })
    for ev in repo.list_guardrail_events(workspace_id=auth.workspace_id, limit=5):
        if ev.get("blocked"):
            alerts.append({
                "id": f"guard-{ev['id']}",
                "type": "security_event",
                "severity": "high",
                "title": f"Blocked {ev['rule_name']}",
                "detail": ev.get("redacted_preview") or "Prompt injection attempt blocked at gateway.",
            })
    for t in repo.list_tenants(workspace_id=auth.workspace_id):
        spent = repo.get_daily_spend(t["id"])
        budget = float(t.get("daily_budget_usd") or 10.0)
        if budget > 0 and spent >= budget * 0.8:
            alerts.append({
                "id": f"budget-{t['id']}",
                "type": "cost_budget_exceeded",
                "severity": "warning" if spent < budget else "critical",
                "title": f"Budget threshold reached for {t['name']}",
                "detail": f"Daily spend ${spent:.4f} / ${budget:.2f}",
            })
    return {"count": len(alerts), "alerts": alerts}

