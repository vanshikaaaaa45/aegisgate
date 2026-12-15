"""Atomic Redis Lua sliding-window RPM rate limiter with explicit fallback policy."""

from __future__ import annotations

import logging
import time
import uuid
from collections import defaultdict
from threading import Lock
from typing import Optional

import redis

logger = logging.getLogger("aegisgate.ratelimit")

_SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local limit = tonumber(ARGV[3])
local member = ARGV[4]

redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms - window_ms)
local current = redis.call('ZCARD', key)
if current >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_ms = window_ms
    if #oldest >= 2 then
        retry_ms = math.max(1000, window_ms - (now_ms - tonumber(oldest[2])))
    end
    return {0, current, math.ceil(retry_ms / 1000)}
end

redis.call('ZADD', key, now_ms, member)
redis.call('PEXPIRE', key, window_ms + 5000)
return {1, current + 1, 0}
"""


class RateLimiterUnavailableError(RuntimeError):
    """Raised when Redis is unavailable and fail_open is False."""


class SlidingWindowRateLimiter:
    """Enforces per-tenant requests-per-minute limits atomically via Redis Lua."""

    def __init__(
        self,
        redis_url: str = "redis://localhost:6381",
        window_seconds: int = 60,
        fail_open: bool = True,
    ) -> None:
        self.redis_url = redis_url
        self.window_seconds = window_seconds
        self.fail_open = fail_open
        self._client: Optional[redis.Redis] = None
        self._lua_sha: Optional[str] = None
        self._local_buckets: dict[str, list[float]] = defaultdict(list)
        self._lock = Lock()

    def _get_redis(self) -> Optional[redis.Redis]:
        if self._client is not None:
            return self._client
        try:
            client = redis.from_url(self.redis_url, decode_responses=True, socket_connect_timeout=1)
            client.ping()
            self._client = client
            self._lua_sha = client.script_load(_SLIDING_WINDOW_LUA)
            return client
        except Exception:
            return None

    def check_and_consume(self, tenant_id: str, rpm_limit: int) -> tuple[bool, int]:
        allowed, count, _ = self.check_and_consume_with_retry(tenant_id, rpm_limit)
        return allowed, count

    def check_and_consume_with_retry(self, tenant_id: str, rpm_limit: int) -> tuple[bool, int, int]:
        """Return (allowed, current_count_in_window, retry_after_seconds)."""
        limit = max(1, int(rpm_limit))
        now = time.time()
        now_ms = int(now * 1000)
        window_ms = self.window_seconds * 1000
        key = f"aegis:rl:{tenant_id}"
        member = f"{now_ms}:{uuid.uuid4().hex[:8]}"

        client = self._get_redis()
        if client is not None:
            try:
                if self._lua_sha:
                    res = client.evalsha(self._lua_sha, 1, key, now_ms, window_ms, limit, member)
                else:
                    res = client.eval(_SLIDING_WINDOW_LUA, 1, key, now_ms, window_ms, limit, member)
                allowed = int(res[0]) == 1
                count = int(res[1])
                retry_after = int(res[2]) if len(res) > 2 else self.window_seconds
                return allowed, count, retry_after
            except Exception as exc:
                logger.warning("Redis rate-limiter error (%s); resetting client", exc)
                self._client = None
                self._lua_sha = None

        if not self.fail_open:
            raise RateLimiterUnavailableError("Redis rate limiter is unavailable and fail_open is disabled")

        # Explicit local fallback when fail_open=True (single-process dev/test mode)
        cutoff = now - self.window_seconds
        with self._lock:
            bucket = [ts for ts in self._local_buckets[tenant_id] if ts > cutoff]
            if len(bucket) >= limit:
                oldest = bucket[0] if bucket else now
                retry_after = max(1, int(self.window_seconds - (now - oldest)))
                self._local_buckets[tenant_id] = bucket
                return False, len(bucket), retry_after
            bucket.append(now)
            self._local_buckets[tenant_id] = bucket
            return True, len(bucket), 0
