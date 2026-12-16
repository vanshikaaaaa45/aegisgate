"""Redis-backed response cache.

Default behaviour is exact match on the prompt plus every parameter that affects the
answer. The optional "semantic" mode is lexical similarity over hashed words and
character trigrams. It is NOT a trained embedding model and cannot tell "safe" from
"unsafe", so it is disabled unless CACHE_SIMILARITY_ENABLED=true.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from typing import Any, Callable, Optional

import redis

_TOKEN_RE = re.compile(r"[a-z0-9_]+")


def embed_prompt(text: str, dims: int = 256) -> list[float]:
    """Fast deterministic L2-normalized token + 3-gram embedding vector."""
    vec = [0.0] * dims
    cleaned = (text or "").strip().lower()
    if not cleaned:
        vec[0] = 1.0
        return vec

    tokens = _TOKEN_RE.findall(cleaned)
    features: list[tuple[str, float]] = []
    for tok in tokens:
        features.append((f"w:{tok}", 2.0))
        if len(tok) >= 3:
            for i in range(len(tok) - 2):
                features.append((f"g:{tok[i : i + 3]}", 1.0))

    if not features:
        features.append((f"raw:{cleaned[:64]}", 1.0))

    for feat, weight in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % dims
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign * weight

    norm = math.sqrt(sum(v * v for v in vec))
    if norm == 0.0:
        vec[0] = 1.0
        return vec
    return [round(v / norm, 6) for v in vec]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


class SemanticCache:
    """Stores and retrieves semantically similar LLM responses per tenant."""

    def __init__(
        self,
        redis_url: str = "redis://localhost:6381",
        ttl_seconds: int = 3600,
        max_entries_per_tenant: int = 100,
        allow_local_fallback: bool = True,
        similarity_enabled: bool = False,
        hash_prompts_only: bool = False,
        embedding_fn: Optional[Callable[[str], list[float]]] = None,
        min_safe_similarity: float = 0.85,
    ) -> None:
        self.similarity_enabled = similarity_enabled
        self.hash_prompts_only = hash_prompts_only
        self.embedding_fn = embedding_fn
        self.min_safe_similarity = float(min_safe_similarity)
        self.redis_url = redis_url
        self.ttl_seconds = ttl_seconds
        self.max_entries = max_entries_per_tenant
        self.allow_local_fallback = allow_local_fallback
        self._client: Optional[redis.Redis] = None
        self._local_cache: dict[str, list[dict[str, Any]]] = {}

    def _get_redis(self) -> Optional[redis.Redis]:
        if self._client is not None:
            return self._client
        try:
            client = redis.from_url(self.redis_url, decode_responses=True, socket_connect_timeout=1)
            client.ping()
            self._client = client
            return client
        except Exception:
            return None

    def _load_entries(self, tenant_id: str) -> list[dict[str, Any]]:
        now = time.time()
        client = self._get_redis()
        if client is not None:
            try:
                raw_items = client.lrange(f"aegis:semcache:{tenant_id}", 0, self.max_entries - 1)
                parsed = [json.loads(x) for x in raw_items]
                return [item for item in parsed if item.get("expires_at", 0) > now]
            except Exception:
                self._client = None
        if not self.allow_local_fallback:
            return []
        items = self._local_cache.get(tenant_id, [])
        return [item for item in items if item.get("expires_at", 0) > now]

    @staticmethod
    def build_context_hashes(
        *,
        tenant_id: str,
        prompt: str,
        messages: Optional[list[dict[str, Any]]] = None,
        model: str = "",
        temperature: float = 0.0,
        max_tokens: int = 512,
        routing_mode: str = "auto",
        extra_params: Optional[dict[str, Any]] = None,
    ) -> tuple[str, str]:
        """Return (context_hash, exact_hash) scoped to tenant, model, all generation params, and prior turns."""
        msgs = messages or [{"role": "user", "content": prompt}]
        last_user_idx = -1
        for i in range(len(msgs) - 1, -1, -1):
            if msgs[i].get("role") == "user":
                last_user_idx = i
                break
        prefix_msgs = [m for idx, m in enumerate(msgs) if idx != last_user_idx]
        ctx_payload = json.dumps(
            {
                "tenant_id": tenant_id,
                "model": model,
                "temperature": round(float(temperature), 3),
                "max_tokens": int(max_tokens),
                "routing_mode": routing_mode,
                "extra_params": extra_params or {},
                "prefix_msgs": prefix_msgs,
                "prompt_position": last_user_idx,
            },
            sort_keys=True,
        )
        context_hash = hashlib.sha256(ctx_payload.encode("utf-8")).hexdigest()[:24]
        exact_payload = f"{context_hash}::{prompt}"
        exact_hash = hashlib.sha256(exact_payload.encode("utf-8")).hexdigest()[:32]
        return context_hash, exact_hash

    def lookup(
        self,
        tenant_id: str,
        prompt: str,
        threshold: float = 0.90,
        *,
        messages: Optional[list[dict[str, Any]]] = None,
        model: str = "",
        temperature: float = 0.0,
        max_tokens: int = 512,
        routing_mode: str = "auto",
        extra_params: Optional[dict[str, Any]] = None,
    ) -> Optional[dict[str, Any]]:
        entries = self._load_entries(tenant_id)
        if not entries:
            return None
        context_hash, exact_hash = self.build_context_hashes(
            tenant_id=tenant_id,
            prompt=prompt,
            messages=messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            routing_mode=routing_mode,
            extra_params=extra_params,
        )
        # 1. Exact canonical match first (safe across all settings)
        for item in entries:
            if item.get("exact_hash") == exact_hash:
                return {**item, "similarity": 1.0, "match_type": "exact"}

        if not self.similarity_enabled or float(threshold) >= 0.99:
            return None

        # 2. Scoped semantic match only within identical context_hash (same system prompt, history, model, params)
        scoped = [item for item in entries if item.get("context_hash") == context_hash]
        if not scoped:
            return None

        query_vec = self._embed(prompt)
        effective_threshold = max(float(threshold), self.min_safe_similarity) if self.embedding_fn is not None else float(threshold)
        best_sim = -1.0
        best_entry: Optional[dict[str, Any]] = None
        for item in scoped:
            sim = cosine_similarity(query_vec, item["embedding"])
            if sim > best_sim:
                best_sim = sim
                best_entry = item
        if best_entry is not None and best_sim >= effective_threshold:
            return {**best_entry, "similarity": round(best_sim, 4), "match_type": "embedding" if self.embedding_fn is not None else "semantic"}
        return None

    def _embed(self, prompt: str) -> list[float]:
        if self.embedding_fn is not None:
            try:
                vec = self.embedding_fn(prompt)
                if vec and isinstance(vec, list):
                    return [float(x) for x in vec]
            except Exception:
                pass
        return embed_prompt(prompt)

    def store(
        self,
        *,
        tenant_id: str,
        prompt: str,
        response_text: str,
        model_used: str,
        provider: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_saved_usd: float,
        messages: Optional[list[dict[str, Any]]] = None,
        model_requested: str = "",
        temperature: float = 0.0,
        max_tokens: int = 512,
        routing_mode: str = "auto",
        extra_params: Optional[dict[str, Any]] = None,
        store_prompt_text: bool = True,
    ) -> None:
        context_hash, exact_hash = self.build_context_hashes(
            tenant_id=tenant_id,
            prompt=prompt,
            messages=messages,
            model=model_requested,
            temperature=temperature,
            max_tokens=max_tokens,
            routing_mode=routing_mode,
            extra_params=extra_params,
        )
        keep_text = bool(store_prompt_text) and not self.hash_prompts_only
        prompt_sha = hashlib.sha256((prompt or "").encode("utf-8")).hexdigest()
        entry = {
            "context_hash": context_hash,
            "exact_hash": exact_hash,
            "prompt_sha256": prompt_sha,
            "prompt": prompt[:500] if keep_text else "",
            "embedding": self._embed(prompt) if self.similarity_enabled else [],
            "response_text": response_text,
            "model_used": model_used,
            "provider": provider,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "cost_saved_usd": cost_saved_usd,
            "expires_at": time.time() + self.ttl_seconds,
        }
        client = self._get_redis()
        if client is not None:
            try:
                key = f"aegis:semcache:{tenant_id}"
                pipe = client.pipeline()
                pipe.lpush(key, json.dumps(entry))
                pipe.ltrim(key, 0, self.max_entries - 1)
                pipe.expire(key, self.ttl_seconds)
                pipe.execute()
                return
            except Exception:
                self._client = None

        if not self.allow_local_fallback:
            return
        bucket = self._local_cache.setdefault(tenant_id, [])
        bucket.insert(0, entry)
        del bucket[self.max_entries :]

    def stats(self, tenant_ids: Optional[list[str]] = None) -> dict[str, Any]:
        """Return live cached entry count and backend mode."""
        now = time.time()
        client = self._get_redis()
        if client is not None:
            try:
                if tenant_ids is None:
                    keys = client.keys("aegis:semcache:*")
                else:
                    keys = [f"aegis:semcache:{t}" for t in tenant_ids if client.exists(f"aegis:semcache:{t}")]
                total = sum(client.llen(k) for k in keys)
                return {
                    "backend": "redis",
                    "match_mode": "exact+lexical" if self.similarity_enabled else "exact",
                    "cached_entries": int(total),
                    "tenant_buckets": len(keys),
                    "ttl_seconds": self.ttl_seconds,
                    "max_entries_per_tenant": self.max_entries,
                }
            except Exception:
                self._client = None

        buckets = [
            items for tid, items in self._local_cache.items() if tenant_ids is None or tid in tenant_ids
        ]
        total = sum(len([i for i in items if i.get("expires_at", 0) > now]) for items in buckets)
        return {
            "backend": "in-memory",
            "match_mode": "exact+lexical" if self.similarity_enabled else "exact",
            "cached_entries": int(total),
            "tenant_buckets": len(buckets),
            "ttl_seconds": self.ttl_seconds,
            "max_entries_per_tenant": self.max_entries,
        }

    def clear(self, tenant_id: Optional[str] = None) -> int:
        """Clear cached entries for one tenant or all tenants."""
        removed = 0
        client = self._get_redis()
        if client is not None:
            try:
                keys = [f"aegis:semcache:{tenant_id}"] if tenant_id else client.keys("aegis:semcache:*")
                if keys:
                    removed += sum(int(client.llen(k)) for k in keys)
                    client.delete(*keys)
            except Exception:
                self._client = None
        if tenant_id:
            removed += len(self._local_cache.pop(tenant_id, []))
        else:
            removed += sum(len(v) for v in self._local_cache.values())
            self._local_cache.clear()
        return removed

