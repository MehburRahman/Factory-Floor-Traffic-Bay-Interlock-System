"""SQL lives here and only here. Every write function takes a connection, so the SERVICE decides the
transaction boundaries (state + audit + telemetry event commit together or not at all)."""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import asyncpg

from app.domain.effects import AuditEntry
from app.domain.models import JunctionState

from .codec import config_from_json, config_to_json, state_from_json, state_to_json


class ConcurrencyConflict(Exception):
    """Another writer changed the junction since we read it (version mismatch)."""


@dataclass(frozen=True, slots=True)
class Snapshot:
    """A junction state together with the DB version it corresponds to."""
    state: JunctionState
    version: int


def _row_to_snapshot(row: asyncpg.Record) -> Snapshot:
    return Snapshot(state_from_json(row["state"], config_from_json(row["config"])), row["version"])


# ---------------------------------------------------------------- junctions -------------------
async def insert_junction(conn: asyncpg.Connection, state: JunctionState) -> bool:
    """False if the id already exists."""
    row = await conn.fetchrow(
        """INSERT INTO junctions (id, name, config, state, mode, version)
           VALUES ($1, $2, $3, $4, $5, 0) ON CONFLICT (id) DO NOTHING RETURNING id""",
        state.junction_id, state.name, config_to_json(state.config), state_to_json(state), state.mode)
    return row is not None


async def load_junction(conn: asyncpg.Connection, junction_id: str) -> Snapshot | None:
    row = await conn.fetchrow("SELECT config, state, version FROM junctions WHERE id = $1", junction_id)
    return _row_to_snapshot(row) if row else None


async def load_all_junctions(conn: asyncpg.Connection) -> tuple[list[Snapshot], dict[str, str]]:
    """Every junction that decodes, plus {id: reason} for rows that do not (e.g. a config that a newer,
    stricter safety rule rejects). Rows are decoded ONE BY ONE: one bad row must not stop the others."""
    rows = await conn.fetch("SELECT id, config, state, version FROM junctions ORDER BY id")
    good: list[Snapshot] = []
    bad: dict[str, str] = {}
    for r in rows:
        try:
            good.append(_row_to_snapshot(r))
        except Exception as e:  # noqa: BLE001 - any undecodable row is quarantined, never fatal
            bad[r["id"]] = f"{type(e).__name__}: {e}"
    return good, bad


async def save_state(conn: asyncpg.Connection, state: JunctionState, expected_version: int) -> int:
    """Optimistic concurrency: only succeeds if nobody else wrote since `expected_version`.
    The UPDATE also row-locks until commit, so a second writer waits and then sees the new version."""
    new_version = await conn.fetchval(
        """UPDATE junctions SET state = $2, mode = $3, version = version + 1, updated_at = now()
           WHERE id = $1 AND version = $4 RETURNING version""",
        state.junction_id, state_to_json(state), state.mode, expected_version)
    if new_version is None:
        raise ConcurrencyConflict(f"junction {state.junction_id}: expected version {expected_version}")
    return new_version


# ---------------------------------------------------------------- telemetry -------------------
async def insert_telemetry_event(conn: asyncpg.Connection, event_id: str, junction_id: str,
                                 payload: dict[str, Any], outcome: str, received_at: datetime) -> bool:
    """False if event_id was already recorded (the caller then rolls the whole transaction back)."""
    row = await conn.fetchrow(
        """INSERT INTO telemetry_events (event_id, junction_id, payload, outcome, received_at)
           VALUES ($1, $2, $3, $4, $5) ON CONFLICT (event_id) DO NOTHING RETURNING event_id""",
        event_id, junction_id, payload, outcome, received_at)
    return row is not None


async def get_telemetry_payload(conn: asyncpg.Connection, event_id: str) -> dict[str, Any] | None:
    return await conn.fetchval("SELECT payload FROM telemetry_events WHERE event_id = $1", event_id)


# ---------------------------------------------------------------- audit -----------------------
def _audit_row(r: asyncpg.Record) -> dict[str, Any]:
    return {"id": r["id"], "junction_id": r["junction_id"], "ts": r["ts"].isoformat(),
            "event_type": r["event_type"], "direction": r["direction"], "mode": r["mode"],
            "actor": r["actor"], "details": r["details"]}


async def append_audit(conn: asyncpg.Connection, junction_id: str, mode: str, ts: datetime,
                       entries: tuple[AuditEntry, ...] | list[AuditEntry]) -> list[dict[str, Any]]:
    """All entries of one decision in ONE round-trip (INSERT ... SELECT FROM unnest)."""
    if not entries:
        return []
    rows = await conn.fetch(
        """INSERT INTO audit_log (junction_id, ts, event_type, direction, mode, actor, details)
           SELECT $1, $2, e.event_type, e.direction, $3, e.actor, e.details::jsonb
           FROM unnest($4::text[], $5::text[], $6::text[], $7::text[])
                AS e(event_type, direction, actor, details)
           RETURNING id, junction_id, ts, event_type, direction, mode, actor, details""",
        junction_id, ts, mode,
        [e.event_type for e in entries],
        [e.direction for e in entries],
        [e.actor for e in entries],
        [json.dumps(e.details) for e in entries])
    return sorted((_audit_row(r) for r in rows), key=lambda r: r["id"])


async def query_audit(conn: asyncpg.Connection, junction_id: str, *, event_type: str | None = None,
                      direction: str | None = None, mode: str | None = None,
                      ts_from: datetime | None = None, ts_to: datetime | None = None,
                      before_id: int | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """Newest first, keyset-paginated: pass the last id you saw as `before_id` for the next page."""
    rows = await conn.fetch(
        """SELECT id, junction_id, ts, event_type, direction, mode, actor, details FROM audit_log
           WHERE junction_id = $1
             AND ($2::text IS NULL OR event_type = $2)
             AND ($3::text IS NULL OR direction = $3)
             AND ($4::text IS NULL OR mode = $4)
             AND ($5::timestamptz IS NULL OR ts >= $5)
             AND ($6::timestamptz IS NULL OR ts <= $6)
             AND ($7::bigint IS NULL OR id < $7)
           ORDER BY id DESC LIMIT $8""",
        junction_id, event_type, direction, mode, ts_from, ts_to, before_id, limit)
    return [_audit_row(r) for r in rows]
