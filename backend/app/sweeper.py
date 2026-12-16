"""Reconciliation sweeper for stale 'submitted' gateway requests (background task + CLI)."""

from __future__ import annotations

import argparse
import asyncio
import logging

from app.db import ensure_schema, get_db_conn
from app.tenants_repo import TenantRepository

logger = logging.getLogger("aegisgate.sweeper")


def _reconcile_with_lock(repo: TenantRepository, stale_seconds: int) -> int:
    if not isinstance(repo, TenantRepository):
        return repo.reconcile_stuck_requests(stale_seconds)
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(84729104) AS locked")
            row = cur.fetchone()
            locked = bool(row["locked"] if isinstance(row, dict) else row[0])
            if not locked:
                return 0
            try:
                return repo.reconcile_stuck_requests(stale_seconds)
            finally:
                cur.execute("SELECT pg_advisory_unlock(84729104)")
                conn.commit()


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
            count = await asyncio.to_thread(_reconcile_with_lock, repo, stale_seconds)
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
