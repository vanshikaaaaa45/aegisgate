"""Authentication, password hashing (scrypt), HS256 JWT, and RBAC for AegisGate."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import struct
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional
from urllib.parse import quote, urlsplit

from fastapi import Cookie, Depends, Header, HTTPException, Request, status

from app.config import get_settings


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def hash_password(password: str) -> str:
    """Hash a plaintext password using scrypt with a random 16-byte salt."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1, dklen=32)
    return f"scrypt$16384$8$1${salt.hex()}${derived.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verify a plaintext password against a stored scrypt hash in constant time."""
    try:
        algo, n_s, r_s, p_s, salt_hex, hash_hex = stored_hash.split("$")
        if algo != "scrypt":
            return False
        derived = hashlib.scrypt(
            password.encode("utf-8"),
            salt=bytes.fromhex(salt_hex),
            n=int(n_s),
            r=int(r_s),
            p=int(p_s),
            dklen=32,
        )
        return hmac.compare_digest(derived.hex(), hash_hex)
    except Exception:
        return False


def create_access_token(
    *,
    user_id: str,
    email: str,
    workspace_id: str,
    role: str,
    ttl_seconds: Optional[int] = None,
) -> str:
    settings = get_settings()
    now = int(time.time())
    exp = now + (ttl_seconds if ttl_seconds is not None else settings.access_token_ttl_seconds)
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64url_encode(
        json.dumps(
            {
                "jti": secrets.token_hex(16),
                "sub": str(user_id),
                "email": email,
                "workspace_id": str(workspace_id),
                "role": role,
                "iat": now,
                "exp": exp,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = hmac.new(settings.jwt_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url_encode(sig)}"


def decode_access_token(token: str) -> dict:
    settings = get_settings()
    try:
        parts = token.split(".")
        if len(parts) != 3:
            raise ValueError("Malformed token")
        header_b64, payload_b64, sig_b64 = parts
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(settings.jwt_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
        actual_sig = _b64url_decode(sig_b64)
        if not hmac.compare_digest(expected_sig, actual_sig):
            raise ValueError("Invalid signature")
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if payload.get("purpose") == "mfa_challenge":
            raise ValueError("MFA challenge token cannot be used as access token")
        if int(payload.get("exp", 0)) < int(time.time()):
            raise ValueError("Token expired")
        if not payload.get("sub") or not payload.get("workspace_id"):
            raise ValueError("Incomplete claims")
        return payload
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token",
        ) from exc


def create_mfa_challenge_token(
    *,
    user_id: str,
    email: str,
    workspace_id: str,
    role: str,
    ttl_seconds: int = 300,
) -> str:
    settings = get_settings()
    now = int(time.time())
    header = _b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload = _b64url_encode(
        json.dumps(
            {
                "jti": secrets.token_hex(16),
                "purpose": "mfa_challenge",
                "sub": str(user_id),
                "email": email,
                "workspace_id": str(workspace_id),
                "role": role,
                "iat": now,
                "exp": now + ttl_seconds,
            },
            separators=(",", ":"),
        ).encode("utf-8")
    )
    signing_input = f"{header}.{payload}".encode("ascii")
    sig = hmac.new(settings.jwt_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header}.{payload}.{_b64url_encode(sig)}"


def decode_mfa_challenge_token(token: str) -> dict[str, Any]:
    settings = get_settings()
    try:
        parts = token.split(".")
        if len(parts) != 3:
            raise ValueError("Malformed MFA token")
        header_b64, payload_b64, sig_b64 = parts
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
        expected_sig = hmac.new(settings.jwt_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
        if not hmac.compare_digest(expected_sig, _b64url_decode(sig_b64)):
            raise ValueError("Invalid signature")
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
        if payload.get("purpose") != "mfa_challenge":
            raise ValueError("Not an MFA challenge token")
        if int(payload.get("exp", 0)) < int(time.time()):
            raise ValueError("MFA challenge expired")
        return payload
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired MFA challenge token",
        ) from exc


def hash_security_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def _totp_hotp(secret: str, counter: int, digits: int = 6) -> str:
    padded = secret.strip().upper()
    padded += "=" * ((8 - len(padded) % 8) % 8)
    key = base64.b32decode(padded, casefold=True)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10 ** digits)
    return str(code_int).zfill(digits)


def totp_code(secret: str, for_time: Optional[int] = None, step: int = 30, digits: int = 6) -> str:
    ts = int(time.time()) if for_time is None else int(for_time)
    return _totp_hotp(secret, ts // step, digits=digits)


def verify_totp(secret: str, code: str, window: int = 1, step: int = 30, digits: int = 6) -> bool:
    cleaned = (code or "").strip().replace(" ", "")
    if not cleaned.isdigit() or len(cleaned) != digits or not secret:
        return False
    now_counter = int(time.time()) // step
    for offset in range(-window, window + 1):
        expected = _totp_hotp(secret, now_counter + offset, digits=digits)
        if hmac.compare_digest(expected, cleaned):
            return True
    return False


def build_totp_uri(secret: str, email: str, issuer: str = "AegisGate") -> str:
    label = quote(f"{issuer}:{email}")
    return f"otpauth://totp/{label}?secret={secret}&issuer={quote(issuer)}&algorithm=SHA1&digits=6&period=30"


def normalize_recovery_code(code: str) -> str:
    return (code or "").strip().upper().replace("-", "").replace(" ", "")


def generate_recovery_codes(count: int = 8) -> list[str]:
    codes: list[str] = []
    for _ in range(count):
        raw = secrets.token_hex(4).upper()
        codes.append(f"{raw[:4]}-{raw[4:]}")
    return codes


@dataclass
class AuthContext:
    user_id: str
    email: str
    full_name: str
    workspace_id: str
    workspace_name: str
    role: str
    token_jti: str = ""
    token_exp: int = 0


def _validate_cookie_csrf(request: Request) -> None:
    """Enforce Origin/Referer check against CORS_ORIGINS for state-changing cookie-auth requests."""
    if request.method.upper() not in ("POST", "PUT", "PATCH", "DELETE"):
        return
    settings = get_settings()
    allowed = {o.strip().rstrip("/") for o in settings.cors_origins.split(",") if o.strip()}
    if "*" in allowed:
        return
    origin = (request.headers.get("origin") or "").strip().rstrip("/")
    if not origin:
        referer = (request.headers.get("referer") or "").strip()
        if referer:
            parts = urlsplit(referer)
            if parts.scheme and parts.netloc:
                origin = f"{parts.scheme}://{parts.netloc}".rstrip("/")
    if not origin or origin not in allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="CSRF validation failed: Origin or Referer not in CORS_ORIGINS",
        )


async def get_current_auth(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    aegis_session: Optional[str] = Cookie(default=None),
    x_workspace_id: Optional[str] = Header(default=None, alias="X-Workspace-Id"),
) -> AuthContext:
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    elif aegis_session:
        _validate_cookie_csrf(request)
        token = aegis_session.strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required (Bearer token or session cookie missing)",
        )
    claims = decode_access_token(token)
    target_ws = (x_workspace_id or claims["workspace_id"]).strip()

    from app.main import get_repo

    repo = get_repo()
    jti = str(claims.get("jti") or "")
    if jti and repo.is_token_revoked(jti):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session has been revoked; please sign in again",
        )
    member = repo.get_workspace_membership(user_id=str(claims["sub"]), workspace_id=target_ws)
    if not member or not member.get("user_active", True):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied for this workspace",
        )
    return AuthContext(
        user_id=str(member["user_id"]),
        email=str(member["email"]),
        full_name=str(member.get("full_name") or ""),
        workspace_id=str(member["workspace_id"]),
        workspace_name=str(member.get("workspace_name") or ""),
        role=str(member["role"]),
        token_jti=jti,
        token_exp=int(claims.get("exp") or 0),
    )


def require_roles(*allowed_roles: str) -> Callable[[AuthContext], AuthContext]:
    allowed = {r.lower() for r in allowed_roles}

    async def _checker(auth: AuthContext = Depends(get_current_auth)) -> AuthContext:
        if auth.role.lower() not in allowed:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{auth.role}' lacks permission (requires {', '.join(sorted(allowed))})",
            )
        return auth

    return _checker

