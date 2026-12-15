"""PostgreSQL + Redis health checks and connection helpers for AegisGate."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

import psycopg
from psycopg.rows import dict_row
import redis

from app.config import get_settings

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"


@contextmanager
def get_db_conn() -> Iterator[psycopg.Connection]:
    settings = get_settings()
    conn = psycopg.connect(
        settings.database_url,
        row_factory=dict_row,
        connect_timeout=3,
        options="-c statement_timeout=15000",
    )
    try:
        yield conn
    finally:
        conn.close()


def ensure_schema() -> None:
    """Apply versioned SQL migrations in backend/migrations/ once, tracked in schema_migrations."""
    if not MIGRATIONS_DIR.exists():
        return
    sql_files = sorted(MIGRATIONS_DIR.glob("*.sql"))
    if not sql_files:
        return
    with get_db_conn() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(84729103)")
            try:
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                        version    VARCHAR(120) PRIMARY KEY,
                        applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                    """
                )
                cur.execute("SELECT version FROM schema_migrations")
                applied = {str(r["version"]) for r in cur.fetchall()}
                for path in sql_files:
                    if path.name in applied:
                        continue
                    cur.execute(path.read_text(encoding="utf-8"))
                    cur.execute(
                        "INSERT INTO schema_migrations (version) VALUES (%s) ON CONFLICT (version) DO NOTHING",
                        (path.name,),
                    )
                conn.commit()
            except Exception:
                conn.rollback()  # otherwise the unlock below hides the real error
                raise
            finally:
                cur.execute("SELECT pg_advisory_unlock(84729103)")
                conn.commit()


def check_db_health() -> tuple[bool, str]:
    try:
        with get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS ok")
                cur.fetchone()
        return True, "connected"
    except Exception as exc:
        return False, str(exc)


def check_redis_health() -> tuple[bool, str]:
    try:
        client = redis.from_url(get_settings().redis_url, socket_connect_timeout=2)
        client.ping()
        client.close()
        return True, "connected"
    except Exception as exc:
        return False, str(exc)

