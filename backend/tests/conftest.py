"""Shared fixtures. `dsn` = a fresh, empty schema in the `interlock_test` database for each test
(never the dev database). Postgres unreachable -> the DB tests are SKIPPED, the pure suite still runs."""
from __future__ import annotations

import os

import asyncpg
import pytest

TEST_DSN = os.environ.get("TEST_DATABASE_URL", "postgresql://app:app@localhost:5432/interlock_test")


async def _admin_dsn_and_name() -> tuple[str, str]:
    base, name = TEST_DSN.rsplit("/", 1)
    return f"{base}/postgres", name


@pytest.fixture
async def dsn():
    """Fresh, empty test database schema for every test."""
    admin, name = await _admin_dsn_and_name()
    try:
        conn = await asyncpg.connect(admin, timeout=2)
    except (OSError, asyncpg.PostgresError) as e:
        pytest.skip(f"Postgres not reachable ({e!r}) - start it with `docker compose up -d db`")
    try:
        if not await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name):
            await conn.execute(f'CREATE DATABASE "{name}"')
    finally:
        await conn.close()
    conn = await asyncpg.connect(TEST_DSN, timeout=5)
    try:
        # fail fast (not hang) if a leaked connection from an earlier test still holds a lock
        await conn.execute("SET lock_timeout = '5s'; DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
    finally:
        await conn.close()
    return TEST_DSN


