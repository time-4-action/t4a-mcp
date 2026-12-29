"""One small Postgres pool per process, and the schema migrations.

The pool opens and the migrations run on first use. Startup asks for it too, but a database that is
down only makes /health report `degraded`: the server still starts, and recovers by itself.
"""

import asyncio
from contextlib import asynccontextmanager

from psycopg import AsyncConnection
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

import app.config as settings

# Applied in order. Append new ones; never edit one that has shipped.
MIGRATIONS = [
    # 1: moved from MongoDB (collection knowledge_sources).
    """
    CREATE TABLE knowledge_sources (
        id                  text PRIMARY KEY,  -- 24 hex characters; ChromaDB chunk ids start with it
        type                text,              -- file | url | sitemap_child | sitemap_root
        label               text,
        status              text,              -- pending | indexed | error | skipped
        error_message       text,
        original_name       text,
        file_path           text,
        mime_type           text,
        url                 text,
        parent_sitemap_id   text,
        is_sitemap_root     boolean,
        sitemap_child_count integer,
        content_hash        text,
        last_indexed        timestamptz,
        parent_chunk_ids    text[],
        child_chunk_ids     text[],
        summary_chunk_id    text,
        total_chunks        integer,
        parent_chunk_map    jsonb,             -- parent chunk id -> text
        created_at          timestamptz,
        updated_at          timestamptz
    )
    """,
]

# Seconds. Postgres stops a statement by itself after STATEMENT_TIMEOUT; storing a source takes far less.
# QUERY_TIMEOUT is the app's own limit, for a server that no longer answers at all.
STATEMENT_TIMEOUT = 30
QUERY_TIMEOUT = 40
MIGRATION_TIMEOUT = 600
CHECK_TIMEOUT = 3
PING_TIMEOUT = 5

_pool: AsyncConnectionPool | None = None
_migrated = False
_lock = asyncio.Lock()
_late_pings: set[asyncio.Task] = set()  # still running after their timeout; ends with the limits above


async def migrate(conn: AsyncConnection) -> None:
    """Apply pending migrations. Safe with several processes: an advisory lock serialises them."""
    async with conn.transaction():
        # Longer than for queries: a migration may rewrite a table, or wait for the process that does.
        await conn.execute(f"SET LOCAL statement_timeout = '{MIGRATION_TIMEOUT}s'")
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('t4a-mcp-migrate'))")
        await conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations ("
            "version int PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        cur = await conn.execute("SELECT version FROM schema_migrations")
        done = {row["version"] for row in await cur.fetchall()}
        for version, statement in enumerate(MIGRATIONS, start=1):
            if version not in done:
                await conn.execute(statement)
                await conn.execute("INSERT INTO schema_migrations (version) VALUES (%s)", [version])


async def _check(conn: AsyncConnection) -> None:
    async with asyncio.timeout(CHECK_TIMEOUT):
        await AsyncConnectionPool.check_connection(conn)


async def _ready_pool(timeout: float | None) -> AsyncConnectionPool:
    global _pool, _migrated
    if _pool is not None and _migrated:
        return _pool
    async with _lock:
        if _pool is None:
            if not settings.DATABASE_URL:
                raise RuntimeError("DATABASE_URL is not set")
            pool = AsyncConnectionPool(
                settings.DATABASE_URL,
                min_size=1,
                max_size=5,  # the production role allows 30 connections
                timeout=10,
                # Give up quickly and let the next request try again, instead of backing off for minutes.
                reconnect_timeout=10,
                check=_check,
                kwargs={
                    "autocommit": True,
                    "row_factory": dict_row,
                    "connect_timeout": 5,
                    "options": f"-c timezone=UTC -c statement_timeout={STATEMENT_TIMEOUT}s",
                },
                open=False,
            )
            await pool.open()
            _pool = pool
        pool = _pool
    # Outside the lock, so requests don't queue behind each other while the database is down.
    if not _migrated:
        async with asyncio.timeout(MIGRATION_TIMEOUT), pool.connection(timeout=timeout) as conn:
            await migrate(conn)
        _migrated = True
    return pool


@asynccontextmanager
async def connection(timeout: float | None = None):
    pool = await _ready_pool(timeout)
    try:
        async with asyncio.timeout(QUERY_TIMEOUT), pool.connection(timeout=timeout) as conn:
            yield conn
    except TimeoutError:
        raise TimeoutError("Postgres did not answer in time") from None


async def _ping() -> None:
    async with connection(timeout=3) as conn:
        await conn.execute("SELECT 1")


async def ping() -> None:
    """Raises after PING_TIMEOUT at the latest, so /health answers within the container health check's 10 seconds."""
    task = asyncio.create_task(_ping())
    # Not wait_for: that waits for the cancelled query to clean up, up to 10 seconds more on a frozen server.
    done, _ = await asyncio.wait({task}, timeout=PING_TIMEOUT)
    if not done:
        _late_pings.add(task)
        task.add_done_callback(_forget)
        raise TimeoutError(f"Postgres did not answer within {PING_TIMEOUT} seconds")
    task.result()


def _forget(task: asyncio.Task) -> None:
    _late_pings.discard(task)
    if not task.cancelled():
        task.exception()  # already reported as a timeout


async def close() -> None:
    global _pool, _migrated, _lock
    if _pool is not None:
        await _pool.close()
    _pool, _migrated, _lock = None, False, asyncio.Lock()
