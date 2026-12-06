"""Runtime: builds and owns everything (pool, actors, timers, simulator, bus, ticker).

The API (Step 7) talks only to this object. start() = boot recovery, stop() = clean shutdown.

Boot recovery (A9 / C5): load every junction, then send each one Recover. We do NOT rebuild old
timers or trust the stored lamps: the junction re-syncs through ALL_RED -> ACK -> all_red_s, the
same path a brand-new junction takes. A FAIL_SAFE / controller-DEGRADED junction stays that way.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Coroutine
from datetime import datetime
from typing import Any

import asyncpg

from app.domain.effects import AuditEntry
from app.domain.enums import Direction
from app.domain.errors import CommandRejected, InvalidInput
from app.domain.messages import Message, Recover, Tick
from app.domain.models import MIN_ALL_RED_S, MIN_YELLOW_S, JunctionConfig, check_clearance_policy, initial_state
from app.infrastructure import db
from app.infrastructure import repositories as repo
from app.infrastructure.clock import SystemClock
from app.infrastructure.codec import config_to_json
from app.infrastructure.controller import SimSettings, SimulatedController
from app.infrastructure.event_bus import EventBus
from app.infrastructure.timers import TimerService

from .actor import JunctionActor
from .errors import Unavailable, junction_exists, junction_not_found
from .service import JunctionService
from .views import state_view

log = logging.getLogger(__name__)
STOP_TIMEOUT_S = 10.0

DEFAULT_JUNCTION = ("A", "Junction A", JunctionConfig(phase_groups={
    "NS": (Direction.NORTH, Direction.SOUTH), "EW": (Direction.EAST, Direction.WEST)}))


class Runtime:
    def __init__(self, dsn: str, *, tick_s: float = 1.0, seed_default: bool = True,
                 sim_default: SimSettings = SimSettings(), clock: SystemClock | None = None,
                 ask_timeout_s: float = 10.0,
                 min_clearance_s: tuple[float, float] = (MIN_YELLOW_S, MIN_ALL_RED_S)):
        self._dsn = dsn
        self._min_clearance_s = min_clearance_s  # (yellow, all-red) floor; relaxed only by tests
        self.quarantined: dict[str, str] = {}     # junction id -> why it was not started at boot
        self._tick_s = tick_s
        self._seed_default = seed_default
        self._ask_timeout_s = ask_timeout_s
        self.clock = clock or SystemClock()
        self.bus = EventBus()
        self.timers = TimerService(self.tell)
        self.controller = SimulatedController(self.tell, sim_default)
        self.pool: asyncpg.Pool | None = None
        self.service: JunctionService | None = None
        self._actors: dict[str, JunctionActor] = {}
        self._ticker: asyncio.Task | None = None

    # ---------------------------------------------------------------- lifecycle ---------------
    async def start(self) -> None:
        self.pool = await db.create_pool(self._dsn)
        await db.ensure_schema(self.pool)
        self.service = JunctionService(self.pool, clock=self.clock, bus=self.bus,
                                       timers=self.timers, controller=self.controller)
        async with self.pool.acquire() as conn:
            snapshots, self.quarantined = await repo.load_all_junctions(conn)
        for snap in snapshots:
            try:   # rows stored before a stricter rule (e.g. the 5s/2s clearance floor) are not run unsafely
                check_clearance_policy(snap.state.config, *self._min_clearance_s)
            except InvalidInput as e:
                self.quarantined[snap.state.junction_id] = f"{e.code}: {e}"
                continue
            self._spawn(snap).tell(Recover("RECOVERY_AFTER_CRASH"))
        for jid, reason in self.quarantined.items():
            log.error("junction %s NOT started (quarantined) - fix or remove its row: %s", jid, reason)
        if not snapshots and not self.quarantined and self._seed_default:   # seed only an EMPTY table
            jid, name, cfg = DEFAULT_JUNCTION
            with contextlib.suppress(CommandRejected):  # JUNCTION_EXISTS: another instance seeded it first
                await self.create_junction(jid, name, cfg, actor="system")
            if jid not in self._actors:
                await self._adopt(jid)
        self._ticker = asyncio.create_task(self._tick_loop(), name="ticker")
        log.info("runtime started with %d junction(s)", len(self._actors))

    async def stop(self) -> None:
        if self._ticker:
            self._ticker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._ticker
        self.timers.cancel_all()
        # Shutdown must never hang (e.g. a message stuck on a dead DB connection): bounded waits.
        actors = list(self._actors.values())
        self._actors.clear()
        try:
            await asyncio.wait_for(asyncio.gather(*(a.stop() for a in actors)), STOP_TIMEOUT_S)
        except TimeoutError:
            log.error("actors did not stop within %ss - cancelling", STOP_TIMEOUT_S)
            for a in actors:
                a.cancel()
        if self.pool:
            try:
                await asyncio.wait_for(self.pool.close(), 5)
            except TimeoutError:
                log.error("pool did not close gracefully - terminating connections")
                self.pool.terminate()

    async def _tick_loop(self) -> None:
        while True:
            await asyncio.sleep(self._tick_s)
            for actor in list(self._actors.values()):
                actor.tell(Tick())

    # ---------------------------------------------------------------- junctions ---------------
    def _spawn(self, snap: repo.Snapshot) -> JunctionActor:
        actor = JunctionActor(snap, self.service.process, ask_timeout_s=self._ask_timeout_s)
        self._actors[snap.state.junction_id] = actor
        return actor

    async def _adopt(self, junction_id: str) -> None:
        self._spawn(await self.service.reload(junction_id)).tell(Recover("RECOVERY_AFTER_CRASH"))

    async def create_junction(self, junction_id: str, name: str, config: JunctionConfig, *,
                              actor: str = "operator") -> dict[str, Any]:
        """Insert + JUNCTION_CREATED audit in one transaction, then start syncing (ALL_RED first)."""
        check_clearance_policy(config, *self._min_clearance_s)
        state = initial_state(junction_id, name, config)
        async with self.pool.acquire() as conn, conn.transaction():
            if not await repo.insert_junction(conn, state):
                raise junction_exists(junction_id)
            await repo.append_audit(conn, junction_id, state.mode, self.clock.now(), [
                AuditEntry("JUNCTION_CREATED", actor=actor, details={"name": name, "config": config_to_json(config)})])
        actor = self._spawn(repo.Snapshot(state, 0))
        try:
            await actor.ask(Recover("STARTUP_SYNC"))
        except Unavailable:
            # The junction exists now; it must not sit un-synced. tell() is re-delivered until stored.
            # (If the ask only timed out, Recover may run twice: harmless, it just re-sends ALL_RED.)
            actor.tell(Recover("STARTUP_SYNC"))
        return self.view(junction_id)

    def actor(self, junction_id: str) -> JunctionActor:
        try:
            return self._actors[junction_id]
        except KeyError:
            raise junction_not_found(junction_id) from None

    def junction_ids(self) -> list[str]:
        return sorted(self._actors)

    def view(self, junction_id: str) -> dict[str, Any]:
        snap = self.actor(junction_id).snapshot
        return state_view(snap.state, snap.version)

    def views(self) -> list[dict[str, Any]]:
        return [self.view(j) for j in self.junction_ids()]

    async def health(self) -> dict[str, Any]:
        """For GET /api/health: the DB answers and every junction worker is running."""
        async with asyncio.timeout(2):
            async with self.pool.acquire() as conn:
                await conn.fetchval("SELECT 1")
        dead = [j for j, a in self._actors.items() if not a.alive]
        return {"db": "ok", "junctions": len(self._actors), "dead_actors": dead, "quarantined": self.quarantined}

    # ---------------------------------------------------------------- messaging ---------------
    async def ask(self, junction_id: str, msg: Message) -> dict[str, Any]:
        return await self.actor(junction_id).ask(msg)

    def submit(self, junction_id: str, msg: Message) -> Coroutine[Any, Any, dict[str, Any]]:
        """Enqueue NOW, synchronously (keeps arrival order; NotFound for an unknown junction), and
        return the awaitable result, which has the same timeout (503 JUNCTION_TIMEOUT) as ask()."""
        actor = self.actor(junction_id)
        return actor.result(actor.submit(msg))

    def tell(self, junction_id: str, msg: Message) -> None:
        """Used by timers and the simulated controller. Unknown junction (e.g. after shutdown) -> ignored."""
        actor = self._actors.get(junction_id)
        if actor is not None:
            actor.tell(msg)

    async def audit(self, junction_id: str, *, limit: int = 50, before_id: int | None = None,
                    event_type: str | None = None, direction: str | None = None, mode: str | None = None,
                    ts_from: datetime | None = None, ts_to: datetime | None = None) -> list[dict[str, Any]]:
        self.actor(junction_id)                     # 404 for an unknown junction
        async with self.pool.acquire() as conn:
            return await repo.query_audit(conn, junction_id, event_type=event_type, direction=direction,
                                          mode=mode, ts_from=ts_from, ts_to=ts_to, before_id=before_id,
                                          limit=limit)
