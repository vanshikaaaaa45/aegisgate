"""PostgreSQL + Redis health checks and connection helpers for AegisGate."""

from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import queue
import threading
from typing import Iterator

import psycopg
from psycopg.rows import dict_row
import redis

from app.config import get_settings

MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"
_POOL_LOCK = threading.Lock()
_POOLS: dict[str, "queue.LifoQueue[psycopg.Connection]"] = {}
_POOL_MAX = max(2, int(os.getenv("AEGIS_DB_POOL_SIZE", "10")))


def _open_conn(dsn: str) -> psycopg.Connection:
    return psycopg.connect(
        dsn,
        row_factory=dict_row,
        connect_timeout=3,
        options="-c statement_timeout=15000",
    )


@contextmanager
def get_db_conn() -> Iterator[psycopg.Connection]:
    dsn = get_settings().database_url
    with _POOL_LOCK:
        pool = _POOLS.get(dsn)
        if pool is None:
            pool = queue.LifoQueue(maxsize=_POOL_MAX)
            _POOLS[dsn] = pool
    conn: psycopg.Connection | None = None
    try:
        conn = pool.get_nowait()
        if conn.closed:
            conn = None
    except queue.Empty:
        conn = None
    if conn is None:
        conn = _open_conn(dsn)
    try:
        yield conn
    except Exception:
        try:
            if not conn.closed:
                conn.rollback()
        except Exception:
            pass
        raise
    finally:
        try:
            if not conn.closed:
                try:
                    conn.rollback()
                except Exception:
                    conn.close()
                if not conn.closed:
                    try:
                        pool.put_nowait(conn)
                        conn = None
                    except queue.Full:
                        pass
        finally:
            if conn is not None and not conn.closed:
                conn.close()


def close_db_pool() -> None:
    with _POOL_LOCK:
        for pool in _POOLS.values():
            while True:
                try:
                    c = pool.get_nowait()
                except queue.Empty:
                    break
                try:
                    if not c.closed:
                        c.close()
                except Exception:
                    pass
        _POOLS.clear()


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


def check_migrations_applied() -> tuple[bool, str]:
    if not MIGRATIONS_DIR.exists():
        return True, "no_migrations_dir"
    expected = sorted(p.name for p in MIGRATIONS_DIR.glob("*.sql"))
    if not expected:
        return True, "no_migrations"
    try:
        with get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT to_regclass('public.schema_migrations') AS tbl")
                row = cur.fetchone()
                if not row or not row.get("tbl"):
                    return False, "schema_migrations table missing"
                cur.execute("SELECT version FROM schema_migrations")
                applied = {r["version"] for r in cur.fetchall()}
        missing = [v for v in expected if v not in applied]
        if missing:
            return False, f"pending migrations: {len(missing)}"
        return True, f"{len(applied)} applied"
    except Exception as exc:
        return False, str(exc)


def check_db_health() -> tuple[bool, str]:
    try:
        with get_db_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS ok")
                cur.fetchone()
        mig_ok, mig_detail = check_migrations_applied()
        if not mig_ok:
            return False, mig_detail
        return True, f"connected ({mig_detail})"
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

