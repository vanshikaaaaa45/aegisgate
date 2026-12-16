"""Shared Redis Lua circuit breaker with local in-memory fallback."""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional

import redis

from app.metrics import CIRCUIT_REDIS_FALLBACK_TOTAL

logger = logging.getLogger("aegisgate.circuit_breaker")

_ALLOW_LUA = """
local cb_key = KEYS[1]
local probe_key = KEYS[2]
local now = tonumber(ARGV[1])
local probe_ttl = tonumber(ARGV[2])

local open_until = tonumber(redis.call('HGET', cb_key, 'open_until') or '0')
if open_until > 0 then
    if now < open_until then
        return 'OPEN'
    end
    local acquired = redis.call('SET', probe_key, '1', 'NX', 'EX', probe_ttl)
    if acquired then
        return 'HALF_OPEN_PROBE'
    end
    return 'OPEN'
end
return 'CLOSED'
"""

_SUCCESS_LUA = """
local cb_key = KEYS[1]
local probe_key = KEYS[2]
redis.call('HSET', cb_key, 'failures', 0, 'open_until', 0)
redis.call('HINCRBY', cb_key, 'total_successes', 1)
redis.call('EXPIRE', cb_key, 604800)
redis.call('DEL', probe_key)
return 1
"""

_FAILURE_LUA = """
local cb_key = KEYS[1]
local probe_key = KEYS[2]
local threshold = tonumber(ARGV[1])
local recovery = tonumber(ARGV[2])
local now = tonumber(ARGV[3])

local failures = redis.call('HINCRBY', cb_key, 'failures', 1)
redis.call('HINCRBY', cb_key, 'total_failures', 1)
local open_until = tonumber(redis.call('HGET', cb_key, 'open_until') or '0')
if failures >= threshold or open_until > 0 then
    redis.call('HSET', cb_key, 'open_until', tostring(now + recovery))
end
redis.call('EXPIRE', cb_key, 604800)
redis.call('DEL', probe_key)
return failures
"""


@dataclass
class LocalCircuitState:
    failures: int = 0
    open_until: float = 0.0
    total_failures: int = 0
    total_successes: int = 0
    probe_in_flight: bool = False

    def status(self, now: Optional[float] = None) -> str:
        ts = now if now is not None else time.time()
        if self.open_until > ts:
            return "OPEN"
        if self.open_until > 0:
            return "HALF_OPEN"
        return "CLOSED"


class SharedCircuitBreaker:
    """Atomic Redis-backed circuit breaker (Lua + SET NX probe) with local fallback."""

    def __init__(self, redis_url: str = "", probe_ttl_seconds: int = 15) -> None:
        self._redis_url = (redis_url or "").strip()
        self._probe_ttl = max(5, int(probe_ttl_seconds))
        self._client: Optional[redis.Redis] = None
        self._local: dict[str, LocalCircuitState] = {}
        self._lock = threading.Lock()
        self._keys_seen: set[str] = set()
        if self._redis_url:
            try:
                self._client = redis.from_url(self._redis_url, decode_responses=True, socket_connect_timeout=1.5)
            except Exception as exc:
                logger.warning("Failed to initialize Redis circuit breaker client; using local fallback: %s", exc)
                self._client = None

    @staticmethod
    def _cb_key(key: str) -> str:
        return f"aegis:cb:{key}"

    @staticmethod
    def _probe_key(key: str) -> str:
        return f"aegis:cb:probe:{key}"

    def _local_state(self, key: str) -> LocalCircuitState:
        if key not in self._local:
            self._local[key] = LocalCircuitState()
        return self._local[key]

    def _fallback_warn(self, exc: Exception) -> None:
        CIRCUIT_REDIS_FALLBACK_TOTAL.inc()
        logger.warning("Redis circuit breaker unavailable; falling back to local state: %s", exc)

    def allow_request(self, key: str) -> tuple[bool, str]:
        """Return (allowed, state) where state is CLOSED, OPEN, or HALF_OPEN_PROBE."""
        with self._lock:
            self._keys_seen.add(key)
        now = time.time()
        if self._client is not None:
            try:
                res = str(
                    self._client.eval(
                        _ALLOW_LUA,
                        2,
                        self._cb_key(key),
                        self._probe_key(key),
                        f"{now:.6f}",
                        str(self._probe_ttl),
                    )
                )
                return res != "OPEN", res
            except Exception as exc:
                self._fallback_warn(exc)

        with self._lock:
            c = self._local_state(key)
            if c.open_until > 0:
                if now < c.open_until:
                    return False, "OPEN"
                if not c.probe_in_flight:
                    c.probe_in_flight = True
                    return True, "HALF_OPEN_PROBE"
                return False, "OPEN"
            return True, "CLOSED"

    def record_success(self, key: str) -> None:
        with self._lock:
            self._keys_seen.add(key)
        if self._client is not None:
            try:
                self._client.eval(_SUCCESS_LUA, 2, self._cb_key(key), self._probe_key(key))
                return
            except Exception as exc:
                self._fallback_warn(exc)

        with self._lock:
            c = self._local_state(key)
            c.failures = 0
            c.open_until = 0.0
            c.probe_in_flight = False
            c.total_successes += 1

    def record_failure(self, key: str, *, threshold: int, recovery_seconds: int) -> None:
        with self._lock:
            self._keys_seen.add(key)
        now = time.time()
        if self._client is not None:
            try:
                self._client.eval(
                    _FAILURE_LUA,
                    2,
                    self._cb_key(key),
                    self._probe_key(key),
                    str(int(threshold)),
                    str(int(recovery_seconds)),
                    f"{now:.6f}",
                )
                return
            except Exception as exc:
                self._fallback_warn(exc)

        with self._lock:
            c = self._local_state(key)
            c.failures += 1
            c.total_failures += 1
            c.probe_in_flight = False
            if c.failures >= threshold or c.open_until > 0:
                c.open_until = now + recovery_seconds

    def get_state(self, key: str) -> str:
        """Read-only check of the circuit state ('CLOSED', 'OPEN', or 'HALF_OPEN') without consuming a probe."""
        now = time.time()
        if self._client is not None:
            try:
                data = self._client.hgetall(self._cb_key(key))
                open_until = float(data.get("open_until") or 0.0)
                if open_until > now:
                    return "OPEN"
                if open_until > 0:
                    return "HALF_OPEN"
                return "CLOSED"
            except Exception:
                pass
        with self._lock:
            c = self._local.get(key)
            return c.status(now) if c else "CLOSED"

    def get_snapshot(self, workspace_id: Optional[str] = None) -> dict[str, dict[str, object]]:
        ws_prefix = f"{workspace_id}:" if workspace_id else ""
        now = time.time()
        snap: dict[str, dict[str, object]] = {}
        with self._lock:
            keys = [k for k in self._keys_seen if not ws_prefix or k.startswith(ws_prefix)]
        for key in sorted(keys):
            if self._client is not None:
                try:
                    data = self._client.hgetall(self._cb_key(key))
                    failures = int(data.get("failures") or 0)
                    open_until = float(data.get("open_until") or 0.0)
                    total_failures = int(data.get("total_failures") or 0)
                    total_successes = int(data.get("total_successes") or 0)
                    if open_until > now:
                        state = "OPEN"
                    elif open_until > 0:
                        state = "HALF_OPEN"
                    else:
                        state = "CLOSED"
                    snap[key] = {
                        "state": state,
                        "failures": failures,
                        "total_failures": total_failures,
                        "total_successes": total_successes,
                    }
                    continue
                except Exception as exc:
                    self._fallback_warn(exc)
            with self._lock:
                c = self._local_state(key)
                snap[key] = {
                    "state": c.status(now),
                    "failures": c.failures,
                    "total_failures": c.total_failures,
                    "total_successes": c.total_successes,
                }
        return snap
