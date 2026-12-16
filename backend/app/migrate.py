"""Controlled database migration CLI for AegisGate production deployments."""

from __future__ import annotations

import argparse
import sys

from app.db import ensure_schema, get_db_conn


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Apply or inspect AegisGate SQL migrations")
    parser.add_argument("--status", action="store_true", help="Print applied schema_migrations without applying")
    args = parser.parse_args(argv)

    if args.status:
        with get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT version, applied_at FROM schema_migrations ORDER BY version")
                rows = cur.fetchall()
        for r in rows:
            ver = r["version"] if isinstance(r, dict) else r[0]
            ts = r["applied_at"] if isinstance(r, dict) else r[1]
            print(f"{ver}\t{ts}")
        print(f"Total applied: {len(rows)}")
        return 0

    ensure_schema()
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) AS cnt FROM schema_migrations")
            row = cur.fetchone()
            count = int(row["cnt"] if isinstance(row, dict) else row[0])
    print(f"Migrations up to date ({count} applied).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
