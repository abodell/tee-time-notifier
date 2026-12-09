"""
Direct asyncpg connection pool to Supabase's session pooler, used by
scheduled jobs (scanners + alert engine) instead of supabase-py/REST so that
traffic stops counting against Supabase's Log Ingestion (edge_logs) quota.

Connects as the `postgres.<ref>` pooler user (maps to the `postgres` role),
which has rolbypassrls=true in this project — same RLS-bypass behavior as
the service_role REST key, verified directly against the DB.

Connection is built from discrete host/port/user/password/database settings
rather than a single DSN string, since the DB password can contain
characters (!, ?) that are easy to mis-percent-encode in a URL — asyncpg
takes these directly with no encoding involved.
"""
import asyncpg
from app.config import settings

_pool: asyncpg.Pool | None = None


async def init_pool() -> None:
    global _pool
    if not settings.SUPABASE_DB_PASSWORD:
        if settings.USE_DIRECT_PG or settings.PG_SHADOW_VERIFY:
            raise RuntimeError(
                "USE_DIRECT_PG or PG_SHADOW_VERIFY is enabled but SUPABASE_DB_PASSWORD is not set."
            )
        return
    _pool = await asyncpg.create_pool(
        host=settings.SUPABASE_DB_HOST,
        port=settings.SUPABASE_DB_PORT,
        user=settings.SUPABASE_DB_USER,
        password=settings.SUPABASE_DB_PASSWORD,
        database=settings.SUPABASE_DB_NAME,
        min_size=2,
        max_size=10,
        # Supavisor's session-mode pooler supports prepared statements, but
        # disable asyncpg's statement cache anyway as a safety margin against
        # pooler reconnects recycling the underlying server connection.
        statement_cache_size=0,
    )
    print("[PG] Direct Postgres pool initialized.")


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError(
            "Direct Postgres pool was not initialized. Call init_pool() at startup, "
            "and ensure SUPABASE_DB_PASSWORD is set."
        )
    return _pool
