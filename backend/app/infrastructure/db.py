"""Connection pool + schema bootstrap (asyncpg: no ORM, we write the SQL ourselves — C7)."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import asyncpg

log = logging.getLogger(__name__)
SCHEMA_SQL = (Path(__file__).parent / "schema.sql").read_text()
_SCHEMA_LOCK_KEY = 7_420_001          # any constant: serialises concurrent schema setup


async def _init_connection(conn: asyncpg.Connection) -> None:
    # Python dict <-> JSONB transparently, for every connection of the pool.
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def create_pool(dsn: str, *, min_size: int = 1, max_size: int = 10,
                      wait_s: float = 30.0) -> asyncpg.Pool:
    """Retries while Postgres is still starting (e.g. `docker compose up` or a DB restart), instead of
    crashing the backend on the first refused connection."""
    deadline = asyncio.get_running_loop().time() + wait_s
    while True:
        try:
            return await asyncpg.create_pool(dsn, min_size=min_size, max_size=max_size,
                                             init=_init_connection, timeout=5)
        except (OSError, asyncpg.CannotConnectNowError, asyncpg.InvalidCatalogNameError) as e:
            if asyncio.get_running_loop().time() >= deadline or isinstance(e, asyncpg.InvalidCatalogNameError):
                raise
            log.warning("database not ready (%r) - retrying in 1s", e)
            await asyncio.sleep(1)


async def ensure_schema(pool: asyncpg.Pool) -> None:
    async with pool.acquire() as conn, conn.transaction():
        # Two processes starting together must not race on CREATE ... IF NOT EXISTS.
        await conn.execute("SELECT pg_advisory_xact_lock($1)", _SCHEMA_LOCK_KEY)
        await conn.execute(SCHEMA_SQL)
