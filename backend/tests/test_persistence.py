"""Integration tests: real Postgres, real asyncio actors, real timers, simulated controller.

Needs the docker-compose `db` (or TEST_DATABASE_URL). If it is unreachable these tests are SKIPPED,
so the pure domain suite still runs anywhere. Each test gets a freshly created empty schema in a
separate database (`interlock_test`), so tests never see each other's data and never touch dev data.

Timings are scaled down (yellow 0.2s, all-red 0.1s, controller ACK after 10ms, tick 50ms) so a
full light cycle takes well under a second.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from datetime import UTC, datetime

import asyncpg
import pytest

from app.application import service as service_module
from app.application.errors import NotFound, Unavailable
from app.application.runtime import Runtime
from app.domain.effects import Decision
from app.domain.enums import Direction as D, Mode, Stage, TelemetryType, VehicleType
from app.domain.errors import CommandRejected, InvalidInput
from app.domain.messages import ControllerAck, ManualGreenRequest, Reset, Telemetry
from app.domain.models import JunctionConfig
from app.infrastructure import db
from app.infrastructure.controller import SimMode, SimSettings


FAST = JunctionConfig(phase_groups={"NS": (D.NORTH, D.SOUTH), "EW": (D.EAST, D.WEST)},
                      yellow_s=0.2, all_red_s=0.1, min_green_s=0.3, max_green_s=1.0, ack_timeout_s=0.3)


# ---------------------------------------------------------------- fixtures --------------------
@pytest.fixture
async def runtimes(dsn):
    """Factory: start one (or several) runtimes on the test DB; all are stopped at the end."""
    started: list[Runtime] = []

    async def make(*, seed=False, tick_s=0.05, sim=SimSettings(SimMode.AUTO_ACK, 10),
                   min_clearance_s=(0, 0)) -> Runtime:     # (0, 0): fast 0.2s timings (see FAST)
        rt = Runtime(dsn, tick_s=tick_s, seed_default=seed, sim_default=sim, ask_timeout_s=5,
                     min_clearance_s=min_clearance_s)
        await rt.start()
        started.append(rt)
        return rt

    yield make
    for rt in started:
        await rt.stop()


async def wait_until(predicate, timeout: float = 3.0, what: str = "condition"):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out waiting for {what}")
        await asyncio.sleep(0.01)


def stable_green(rt: Runtime, jid: str = "J"):
    s = rt.actor(jid).snapshot.state
    return s.mode == Mode.AUTOMATIC and s.actual_stage == Stage.GREEN and s.pending is None


async def green_junction(rt: Runtime, jid: str = "J") -> None:
    await rt.create_junction(jid, "Test junction", FAST)
    await wait_until(lambda: stable_green(rt, jid), what="boot to green")


def arrival(event_id: str, vehicle: str, direction=D.NORTH, seq=1, vtype=VehicleType.FORKLIFT):
    return Telemetry(event_id, TelemetryType.VEHICLE_ARRIVED, direction, vehicle, vtype, seq,
                     datetime(2026, 1, 1, tzinfo=UTC))


async def db_row(rt: Runtime, jid: str = "J"):
    async with rt.pool.acquire() as conn:
        return await conn.fetchrow("SELECT mode, version, state FROM junctions WHERE id = $1", jid)


async def audit_types(rt: Runtime, jid: str = "J") -> list[str]:
    return [r["event_type"] for r in reversed(await rt.audit(jid, limit=1000))]


# ---------------------------------------------------------------- schema / audit --------------
async def test_schema_setup_is_idempotent(dsn):
    pool = await db.create_pool(dsn)
    try:
        await asyncio.gather(db.ensure_schema(pool), db.ensure_schema(pool))   # concurrent + repeated
        await db.ensure_schema(pool)
    finally:
        await pool.close()


async def test_audit_log_is_append_only_in_the_database(runtimes):
    rt = await runtimes()
    await rt.create_junction("J", "J", FAST)
    async with rt.pool.acquire() as conn:
        for sql in ("UPDATE audit_log SET actor = 'x'", "DELETE FROM audit_log", "TRUNCATE audit_log CASCADE"):
            with pytest.raises(asyncpg.PostgresError, match="append-only"):
                await conn.execute(sql)
        assert await conn.fetchval("SELECT count(*) FROM audit_log") > 0


# ---------------------------------------------------------------- boot / seed / restart -------
async def test_seeds_junction_a_and_starts_syncing(runtimes):
    rt = await runtimes(seed=True)
    assert rt.junction_ids() == ["A"]
    view = rt.view("A")
    assert view["mode"] == "DEGRADED" and view["desired_stage"] == "ALL_RED"
    assert view["config"]["phase_groups"] == {"NS": ["NORTH", "SOUTH"], "EW": ["EAST", "WEST"]}
    assert (await audit_types(rt, "A"))[:2] == ["JUNCTION_CREATED", "RECOVERY_STARTED"]


async def test_new_junction_boots_to_green_and_db_matches_cache(runtimes):
    rt = await runtimes()
    await green_junction(rt)
    snap = rt.actor("J").snapshot
    row = await db_row(rt)
    assert row["version"] == snap.version and row["mode"] == "AUTOMATIC"
    assert row["state"]["actual_stage"] == "GREEN"
    types = await audit_types(rt)
    assert "STAGE_CONFIRMED" in types and "RECOVERY_COMPLETED" in types


async def test_duplicate_junction_and_unknown_junction(runtimes):
    rt = await runtimes()
    await rt.create_junction("J", "J", FAST)
    with pytest.raises(CommandRejected) as e:
        await rt.create_junction("J", "again", FAST)
    assert e.value.code == "JUNCTION_EXISTS"
    with pytest.raises(NotFound):
        await rt.ask("nope", ControllerAck())


async def test_restart_mid_yellow_recovers_through_all_red(runtimes):
    rt1 = await runtimes()
    await green_junction(rt1)
    rt1.controller.configure("J", SimMode.MANUAL)         # the YELLOW command will never be ACKed
    green = rt1.actor("J").snapshot.state.actual_group
    other = D.NORTH if green == "EW" else D.EAST
    await rt1.ask("J", ManualGreenRequest(other, "op1"))
    assert rt1.actor("J").snapshot.state.desired_stage == Stage.YELLOW
    await rt1.stop()                                        # "crash" with a command in flight

    rt2 = await runtimes()                                  # loads from DB, sends Recover
    await wait_until(lambda: stable_green(rt2), what="recovery to green")
    s = rt2.actor("J").snapshot.state
    assert s.manual is None                                  # a restart cancels the manual override
    types = await audit_types(rt2)
    i = types.index("RECOVERY_STARTED", types.index("MANUAL_ACCEPTED"))
    assert "RECOVERY_COMPLETED" in types[i:]


# ---------------------------------------------------------------- telemetry de-dup ------------
async def test_duplicate_event_is_applied_once_and_conflicting_reuse_is_409(runtimes):
    rt = await runtimes()
    await rt.create_junction("J", "J", FAST)
    ev = arrival("evt-1", "F1")
    assert (await rt.ask("J", ev))["status"] == "accepted"
    assert (await rt.ask("J", ev))["status"] == "duplicate"
    assert rt.view("J")["queue_sizes"]["NORTH"] == 1
    with pytest.raises(CommandRejected) as e:
        await rt.ask("J", arrival("evt-1", "F2"))           # same id, different event
    assert e.value.code == "EVENT_ID_CONFLICT"
    async with rt.pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM telemetry_events") == 1
    assert (await audit_types(rt)).count("VEHICLE_ARRIVED") == 1


async def test_duplicate_survives_restart(runtimes):
    rt1 = await runtimes()
    await rt1.create_junction("J", "J", FAST)
    await rt1.ask("J", arrival("evt-1", "F1"))
    await rt1.stop()
    rt2 = await runtimes()
    assert (await rt2.ask("J", arrival("evt-1", "F1")))["status"] == "duplicate"


async def test_invalid_telemetry_is_rejected_without_writing(runtimes):
    rt = await runtimes()
    await rt.create_junction("J", "J", FAST)
    with pytest.raises(InvalidInput):
        await rt.ask("J", arrival("evt-x", "F1", seq=-1))
    async with rt.pool.acquire() as conn:
        assert await conn.fetchval("SELECT count(*) FROM telemetry_events") == 0


# ---------------------------------------------------------------- concurrency -----------------
async def test_20_concurrent_manual_requests_start_exactly_one_transition(runtimes):
    """Plan test 13. The actor serialises the 20 requests: the first starts the ONE transition, later
    requests for the same group extend that override, requests for the other group get 409."""
    rt = await runtimes()
    await green_junction(rt)
    rt.controller.configure("J", SimMode.MANUAL)              # freeze the transition in YELLOW
    before = (await audit_types(rt)).count("TRANSITION_STARTED")
    green = rt.actor("J").snapshot.state.actual_group
    other, same = (D.NORTH, D.EAST) if green == "EW" else (D.EAST, D.NORTH)
    results = await asyncio.gather(*(rt.ask("J", ManualGreenRequest(other if i % 2 == 0 else same, f"op{i}"))
                                     for i in range(20)), return_exceptions=True)
    statuses = [r["status"] if isinstance(r, dict) else r.code for r in results]
    assert statuses[0] == "accepted"
    assert statuses.count("accepted") == 1
    assert statuses.count("extended") == 9
    assert statuses.count("TRANSITION_IN_PROGRESS") == 10
    types = await audit_types(rt)
    assert types.count("TRANSITION_STARTED") == before + 1
    assert types.count("COMMAND_REJECTED") == 10              # refusals are audited too
    assert rt.controller.last_command["J"].stage == Stage.YELLOW


async def test_two_runtimes_writing_the_same_junction_lose_no_update(runtimes):
    """Simulates a 2-instance deploy: each instance has a stale cache half the time. The version
    check detects it, the service reloads + re-decides, so all 20 arrivals end up in the DB."""
    rt1 = await runtimes(tick_s=60)
    await rt1.create_junction("J", "J", FAST)
    rt2 = await runtimes(tick_s=60)
    for i in range(20):
        rt = (rt1, rt2)[i % 2]
        await rt.ask("J", arrival(f"e{i}", f"F{i}", D.WEST))
    row = await db_row(rt1)
    assert len(row["state"]["queues"]["WEST"]) == 20


# ---------------------------------------------------------------- robustness ------------------
async def test_actor_survives_a_crashing_message(runtimes):
    rt = await runtimes()
    await rt.create_junction("J", "J", FAST)
    with pytest.raises(TypeError):
        await rt.ask("J", object())                          # not a message -> bug path
    assert (await rt.ask("J", arrival("e1", "F1")))["status"] == "accepted"


async def test_invariant_violation_is_replaced_by_persisted_fail_safe(runtimes, monkeypatch):
    rt = await runtimes()
    await green_junction(rt)
    real = service_module.decide

    def buggy(state, msg, now):            # a "bug" that flips the lamps without any ACK (breaks I4)
        d = real(state, msg, now)
        if isinstance(msg, Telemetry):
            other = "NS" if state.actual_group == "EW" else "EW"
            return Decision(replace(d.state, actual_group=other, desired_group=other), d.audit)
        return d

    monkeypatch.setattr(service_module, "decide", buggy)
    result = await rt.ask("J", arrival("e1", "F1"))
    assert result["status"] == "fail_safe"
    row = await db_row(rt)
    assert row["mode"] == "FAIL_SAFE"
    assert "INVARIANT_VIOLATION" in await audit_types(rt)
    monkeypatch.setattr(service_module, "decide", real)

    await rt.stop()                                          # FAIL_SAFE must survive a restart
    rt2 = await runtimes()
    await asyncio.sleep(0.3)
    assert rt2.view("J")["mode"] == "FAIL_SAFE"
    await rt2.ask("J", Reset("op1"))                         # only an operator gets it out
    await wait_until(lambda: stable_green(rt2), what="green after reset")


async def test_rejected_operator_command_is_audited(runtimes):
    rt = await runtimes()
    await green_junction(rt)
    with pytest.raises(InvalidInput):
        await rt.ask("J", ManualGreenRequest(D.NORTH, "op7", duration_s=99999))
    row = (await rt.audit("J", event_type="COMMAND_REJECTED"))[0]
    assert row["actor"] == "op7" and row["details"]["code"] == "INVALID_DURATION"


async def test_idle_ticks_do_not_write(runtimes):
    rt = await runtimes()
    await green_junction(rt)
    v = (await db_row(rt))["version"]
    await asyncio.sleep(0.5)                                 # ~10 ticks, no traffic -> rest on green
    assert (await db_row(rt))["version"] == v


async def test_late_ack_times_out_to_degraded_and_is_logged_stale(runtimes):
    rt = await runtimes()
    await green_junction(rt)
    rt.controller.configure("J", SimMode.AUTO_ACK_DELAYED, delay_ms=600)   # > ack_timeout 0.3s
    green = rt.actor("J").snapshot.state.actual_group
    await rt.ask("J", ManualGreenRequest(D.NORTH if green == "EW" else D.EAST, "op1"))
    await wait_until(lambda: rt.actor("J").snapshot.state.mode == Mode.DEGRADED, what="DEGRADED")
    assert rt.actor("J").snapshot.state.degraded_reason == "ACK_TIMEOUT"
    await asyncio.sleep(0.5)                                 # the 600ms ACK arrives after the timeout
    types = await audit_types(rt)
    assert "CONTROLLER_TIMEOUT" in types and "STALE_ACK" in types
    assert rt.actor("J").snapshot.state.mode == Mode.DEGRADED              # a late ACK never auto-heals


# ---------------------------------------------------------------- event bus / audit query -----
async def test_event_bus_streams_audit_and_state(runtimes):
    rt = await runtimes()
    q = rt.bus.subscribe("J")
    await green_junction(rt)
    events = [q.get_nowait() for _ in range(q.qsize())]
    types = {e["type"] for e in events}
    assert types == {"audit", "state"}
    assert events[-1]["type"] in {"audit", "state"}
    last_state = [e for e in events if e["type"] == "state"][-1]["state"]
    assert last_state["actual_stage"] == "GREEN" and "last_seq" not in last_state


async def test_audit_query_filters_and_keyset_pagination(runtimes):
    rt = await runtimes()
    await rt.create_junction("J", "J", FAST)
    for i in range(5):
        await rt.ask("J", arrival(f"e{i}", f"F{i}"))
    page1 = await rt.audit("J", event_type="VEHICLE_ARRIVED", limit=3)
    page2 = await rt.audit("J", event_type="VEHICLE_ARRIVED", limit=3, before_id=page1[-1]["id"])
    ids = [r["id"] for r in page1 + page2]
    assert len(ids) == 5 and ids == sorted(ids, reverse=True)           # newest first, no overlap
    assert {r["details"]["vehicle_id"] for r in page1 + page2} == {f"F{i}" for i in range(5)}
    assert await rt.audit("J", direction="EAST") == []


async def test_failed_commit_sends_nothing_and_keeps_the_old_state(runtimes, monkeypatch):
    """Effects run only AFTER commit: if the write fails, the PLC must not act on the unsaved state."""
    rt = await runtimes()
    await green_junction(rt)
    rt.controller.configure("J", SimMode.MANUAL)
    before_cmd, before = rt.controller.last_command["J"], rt.actor("J").snapshot

    async def broken_save(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(service_module.repo, "save_state", broken_save)
    green = before.state.actual_group
    with pytest.raises(Unavailable):
        await rt.ask("J", ManualGreenRequest(D.NORTH if green == "EW" else D.EAST, "op1"))
    assert rt.controller.last_command["J"] is before_cmd     # no YELLOW was sent
    assert rt.actor("J").snapshot is before                   # cache not advanced
    assert (await db_row(rt))["version"] == before.version


async def test_shutdown_never_hangs_on_a_stuck_actor(runtimes, monkeypatch):
    from app.application import runtime as runtime_module
    monkeypatch.setattr(runtime_module, "STOP_TIMEOUT_S", 0.2)
    rt = await runtimes()
    await rt.create_junction("J", "J", FAST)
    actor = rt.actor("J")

    async def stuck(snap, msg):
        await asyncio.Event().wait()                         # never returns

    actor._process = stuck
    actor.tell(ControllerAck())
    await asyncio.sleep(0.05)
    started = time.monotonic()
    await rt.stop()
    assert time.monotonic() - started < 2


async def test_unstorable_input_is_400_not_503_and_still_audited(runtimes):
    """A NUL byte used to reach Postgres -> looked like an outage (503). Now it is a 400, and the
    refusal is audited with a safe actor value."""
    rt = await runtimes()
    await green_junction(rt)
    with pytest.raises(InvalidInput):
        await rt.ask("J", arrival("e1", "V\x00"))
    with pytest.raises(InvalidInput):
        await rt.ask("J", ManualGreenRequest(D.NORTH, "op\x00"))
    row = (await rt.audit("J", event_type="COMMAND_REJECTED"))[0]
    assert row["actor"] == "anonymous" and row["details"]["code"] == "INVALID_COMMAND"


async def test_production_runtime_rejects_short_clearance(dsn):
    """Default Runtime = the brief's 5s / 2s floor: a junction with 0.2s timings is refused."""
    from app.domain.errors import InvalidInput
    rt = Runtime(dsn)                                     # not started: the check runs before any DB work
    with pytest.raises(InvalidInput, match="yellow_s must be >= 5s"):
        await rt.create_junction("FASTJ", "too fast", FAST)


async def test_a_bad_stored_row_is_quarantined_and_does_not_stop_the_others(runtimes, dsn):
    """A row that a newer, stricter rule rejects (here: a mixed-axis group, C38) must not crash
    start-up: that junction is NOT started, it is reported in health, every other junction runs."""
    rt = await runtimes()
    await rt.create_junction("GOOD", "good", FAST)
    await rt.create_junction("BAD", "bad", FAST)
    await rt.stop()
    conn = await asyncpg.connect(dsn)
    try:
        await conn.execute("""UPDATE junctions SET config = jsonb_set(config, '{phase_groups}',
                              '{"X": ["NORTH", "EAST"], "Y": ["SOUTH", "WEST"]}') WHERE id = 'BAD'""")
    finally:
        await conn.close()
    rt2 = await runtimes()                                            # must not raise
    assert rt2.junction_ids() == ["GOOD"]
    health = await rt2.health()
    assert list(health["quarantined"]) == ["BAD"] and "mixes NORTH/SOUTH" in health["quarantined"]["BAD"]
    await wait_until(lambda: rt2.view("GOOD")["mode"] == "AUTOMATIC", what="GOOD recovers")


async def test_stored_junction_with_short_clearance_is_not_run_by_a_production_runtime(runtimes):
    """A junction stored with 0.2s timings (allowed by the relaxed test floor) is refused by a runtime
    with the brief's 5s/2s floor: running it would break invariant 2."""
    rt = await runtimes()
    await rt.create_junction("FASTJ", "fast", FAST)
    await rt.stop()
    prod = await runtimes(min_clearance_s=(5.0, 2.0))
    assert prod.junction_ids() == []
    assert "yellow_s must be >= 5s" in (await prod.health())["quarantined"]["FASTJ"]
