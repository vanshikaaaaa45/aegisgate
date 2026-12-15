#!/usr/bin/env python3
"""Render the merged production Compose config and verify port & network isolation."""

from __future__ import annotations

import json
import os
import subprocess
import sys


def main() -> int:
    env = os.environ.copy()
    env.setdefault("POSTGRES_USER", "aegis_prod")
    env.setdefault("POSTGRES_PASSWORD", "prod-pg-secret-0123456789abcdef")
    env.setdefault("POSTGRES_DB", "aegisgate")
    env.setdefault("REDIS_PASSWORD", "prod-redis-secret-0123456789abcdef")
    env.setdefault("JWT_SECRET", "prod-jwt-secret-0123456789abcdef0123456789")
    env.setdefault("CREDENTIAL_ENCRYPTION_KEY", "prod-cred-key-0123456789abcdef0123456789")
    env.setdefault("METRICS_TOKEN", "prod-metrics-token-0123456789")
    env.setdefault("CORS_ORIGINS", "https://gateway.example.com")
    env.setdefault("AEGIS_DOMAIN", "gateway.example.com")

    proc = subprocess.run(
        [
            "docker",
            "compose",
            "-f",
            "docker-compose.yml",
            "-f",
            "docker-compose.prod.yml",
            "config",
            "--format",
            "json",
        ],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        print(f"docker compose config failed:\n{proc.stderr}", file=sys.stderr)
        return 1

    cfg = json.loads(proc.stdout)
    services = cfg.get("services", {})

    for svc_name in ("postgres", "redis", "backend", "frontend"):
        ports = services.get(svc_name, {}).get("ports") or []
        if ports:
            print(f"FAIL: {svc_name} publishes ports in production: {ports}", file=sys.stderr)
            return 1

    proxy_ports = sorted(str(p.get("published")) for p in (services.get("proxy", {}).get("ports") or []))
    if proxy_ports != ["443", "80"]:
        print(f"FAIL: proxy ports expected ['443', '80'], got {proxy_ports}", file=sys.stderr)
        return 1

    internal_net = cfg.get("networks", {}).get("aegis-internal", {})
    if not internal_net.get("internal"):
        print("FAIL: aegis-internal network must have internal: true", file=sys.stderr)
        return 1

    redis_cmd = services.get("redis", {}).get("command") or []
    if "--requirepass" not in redis_cmd or "--appendonly" not in redis_cmd:
        print(f"FAIL: redis must enable --requirepass and --appendonly in prod: {redis_cmd}", file=sys.stderr)
        return 1

    print("PASS: production compose config isolates postgres/redis/backend/frontend and exposes only proxy 80/443.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
