"""Reconciliation sweeper for stale 'submitted' gateway requests (background task + CLI)."""

from __future__ import annotations

import argparse
import asyncio
import logging

from app.db import ensure_schema
from app.tenants_repo import TenantRepository

logger = logging.getLogger("aegisgate.sweeper")


async def run_sweeper_loop(
    repo: TenantRepository,
    *,
    interval_seconds: int = 60,
    stale_seconds: int = 300,
) -> None:
    """Periodically reconcile stale 'submitted' requests and run workspace retention cleanup."""
    tick = 0
    while True:
        try:
            count = await asyncio.to_thread(repo.reconcile_stuck_requests, stale_seconds)
            if count:
                logger.warning("Reconciled %d stale submitted gateway_requests", count)
            if tick % 10 == 0 and hasattr(repo, "run_retention_cleanup"):
                await asyncio.to_thread(repo.run_retention_cleanup)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Reconciliation/retention sweeper iteration failed: %s", exc)
        tick += 1
        await asyncio.sleep(max(5, int(interval_seconds)))


def main() -> int:
    parser = argparse.ArgumentParser(description="Reconcile stale submitted AegisGate requests")
    parser.add_argument("--stale-seconds", type=int, default=300, help="Age threshold in seconds")
    args = parser.parse_args()
    ensure_schema()
    repo = TenantRepository()
    count = repo.reconcile_stuck_requests(stale_seconds=args.stale_seconds)
    print(f"Reconciled {count} stale request(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
