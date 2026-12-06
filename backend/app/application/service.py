"""JunctionService.process(snapshot, message) -> (new snapshot, result).

This is the ONLY code that turns a decision into reality. Order matters and every step has a reason:

  1. decide()            pure engine; DomainError = refusal (operator refusals are audited)
  2. assert_safe()       last line of defence; a violation is replaced by fail_safe_decision()
  3. skip the DB?        nothing changed and nothing to log (e.g. most Ticks) -> no write at all
  4. ONE transaction     telemetry event row + state (UPDATE ... WHERE version) + audit rows.
                         All or nothing: "event seen", "state changed" and "audited" never disagree.
  5. effects             AFTER commit: controller command + timers. Never act on an unsaved state.
  6. publish             state + audit to the event bus (SSE)

The actor guarantees process() runs one message at a time per junction, so the cached snapshot
is current unless ANOTHER PROCESS wrote; the version check catches that, we reload and re-decide
(up to 3 tries). That is a safety net only: one backend instance must own the junctions, because
two instances would each run their own timers and controller commands for the same junction.
"""
from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

import asyncpg

from app.domain.effects import AuditEntry, Decision, ScheduleTimer, SendToController
from app.domain.engine import decide, fail_safe_decision
from app.domain.errors import DomainError, InvariantViolation
from app.domain.invariants import assert_safe
from app.domain.messages import ManualGreenRequest, Message, Reset, ReturnToAutomatic, Telemetry
from app.infrastructure import repositories as repo
from app.infrastructure.clock import SystemClock
from app.infrastructure.controller import SimulatedController
from app.infrastructure.event_bus import EventBus
from app.infrastructure.repositories import ConcurrencyConflict, Snapshot
from app.infrastructure.timers import TimerService

from .errors import Unavailable, event_id_conflict, junction_not_found
from .views import state_view

log = logging.getLogger(__name__)

OPERATOR_COMMANDS = (ManualGreenRequest, ReturnToAutomatic, Reset)
MAX_CONFLICT_RETRIES = 3


class _Duplicate(Exception):
    """Internal: raised inside the transaction to roll it back when event_id was already seen."""


def telemetry_payload(junction_id: str, msg: Telemetry) -> dict[str, Any]:
    """What we store for an event_id and compare on a repeat. junction_id is part of it, so the same
    event_id sent to a different junction is a conflict, not a duplicate."""
    return {"junction_id": junction_id, "event_type": str(msg.event_type), "direction": str(msg.direction),
            "vehicle_id": msg.vehicle_id, "vehicle_type": str(msg.vehicle_type),
            "sequence_no": msg.sequence_no, "timestamp": msg.timestamp.isoformat()}


class JunctionService:
    def __init__(self, pool: asyncpg.Pool, *, clock: SystemClock, bus: EventBus,
                 timers: TimerService, controller: SimulatedController):
        self._pool, self._clock, self._bus = pool, clock, bus
        self._timers, self._controller = timers, controller

    async def process(self, snap: Snapshot, msg: Message) -> tuple[Snapshot, dict[str, Any]]:
        for _ in range(MAX_CONFLICT_RETRIES):
            try:
                return await self._attempt(snap, msg)
            except ConcurrencyConflict:
                # Another process wrote this junction. Our cached state is stale: reload, decide again.
                log.warning("version conflict on %s - reloading", snap.state.junction_id)
                snap = await self.reload(snap.state.junction_id)
        raise Unavailable("CONCURRENT_UPDATE", "Junction is being updated elsewhere; retry the request.")

    async def reload(self, junction_id: str) -> Snapshot:
        async with self._pool.acquire() as conn:
            snap = await repo.load_junction(conn, junction_id)
        if snap is None:
            raise junction_not_found(junction_id)
        return snap

    # ------------------------------------------------------------------------------------------
    async def _attempt(self, snap: Snapshot, msg: Message) -> tuple[Snapshot, dict[str, Any]]:
        now = self._clock.now()
        prev = snap.state
        jid = prev.junction_id

        try:
            decision = decide(prev, msg, now)
        except DomainError as e:
            if isinstance(msg, OPERATOR_COMMANDS):
                await self._audit_rejection(prev, msg, e, now)
            raise

        try:
            assert_safe(prev, decision.state, now)
        except InvariantViolation as e:
            # A bug produced an unsafe state. Discard it, persist FAIL_SAFE instead, keep running.
            log.critical("INVARIANT VIOLATION on %s after %s: %s", jid, type(msg).__name__, e)
            decision = fail_safe_decision(prev, str(e), now)
            decision = Decision(decision.state, decision.audit, decision.effects,
                                {"status": "fail_safe", "message": "Unsafe state prevented; junction is in FAIL_SAFE."})

        changed = decision.state is not prev
        is_telemetry = isinstance(msg, Telemetry)
        if not changed and not decision.audit and not is_telemetry:
            self._run_effects(jid, decision)          # normally none; kept so no effect is ever lost
            return snap, decision.result

        version, rows = snap.version, []
        async with self._pool.acquire() as conn:
            try:
                async with conn.transaction():
                    if is_telemetry:
                        payload = telemetry_payload(jid, msg)
                        outcome = decision.result.get("status", "accepted")
                        if not await repo.insert_telemetry_event(conn, msg.event_id, jid, payload, outcome, now):
                            raise _Duplicate          # rolls back: nothing of this attempt is kept
                    if changed:
                        version = await repo.save_state(conn, decision.state, snap.version)
                    rows = await repo.append_audit(conn, jid, decision.state.mode, now, decision.audit)
            except _Duplicate:
                if await repo.get_telemetry_payload(conn, msg.event_id) != payload:
                    raise event_id_conflict(msg.event_id) from None
                return snap, {"status": "duplicate"}

        new_snap = Snapshot(decision.state, version)
        self._run_effects(jid, decision)
        self._publish(new_snap, rows, state_changed=changed)
        return new_snap, decision.result

    async def _audit_rejection(self, state, msg: Message, err: DomainError, now: datetime) -> None:
        """An operator's refused command is part of the story ("who tried what, and why was it refused")."""
        op = getattr(msg, "operator_id", "")
        # the refusal may BE an invalid operator_id: never put un-storable text in the actor column
        actor = op if op and len(op) <= 128 and op.isprintable() else "anonymous"
        entry = AuditEntry("COMMAND_REJECTED", actor=actor,
                           direction=getattr(msg, "direction", None),
                           details={"command": type(msg).__name__, "code": err.code, "message": err.message})
        try:
            async with self._pool.acquire() as conn:
                rows = await repo.append_audit(conn, state.junction_id, state.mode, now, [entry])
            self._publish(None, rows, state_changed=False, junction_id=state.junction_id)
        except Exception:      # the caller must still get the real refusal, not a DB error
            log.exception("could not audit rejected command on %s", state.junction_id)

    def _run_effects(self, jid: str, decision: Decision) -> None:
        for effect in decision.effects:
            try:
                if isinstance(effect, SendToController):
                    self._controller.send(jid, effect)
                elif isinstance(effect, ScheduleTimer):
                    self._timers.schedule(jid, effect)
            except Exception:
                # The state is already committed. A lost command is caught by its ACK timeout and a
                # lost timer by the next ones, so log and continue rather than crash the actor.
                log.exception("effect %s failed on %s", effect, jid)

    def _publish(self, snap: Snapshot | None, rows: list[dict[str, Any]], *, state_changed: bool,
                 junction_id: str | None = None) -> None:
        jid = junction_id or snap.state.junction_id
        for row in rows:
            self._bus.publish(jid, {"type": "audit", "entry": row})
        if state_changed and snap is not None and self._bus.subscriber_count(jid):   # no viewer -> skip the view build
            self._bus.publish(jid, {"type": "state", "state": state_view(snap.state, snap.version)})
