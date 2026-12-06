"""JunctionActor in isolation (no DB): a fake `process` records what it receives."""
import asyncio

import pytest

from app.application import actor as actor_module
from app.application.actor import JunctionActor
from app.application.errors import Unavailable
from app.domain.enums import TimerKind
from app.domain.errors import CommandRejected
from app.domain.messages import ControllerAck, Tick, TimerFired
from app.domain.models import initial_state
from app.infrastructure.repositories import Snapshot

from .helpers import CFG


def snap(version=0):
    return Snapshot(initial_state("A", "A", CFG), version)


class FakeProcess:
    def __init__(self, fail_times=0, error=OSError("db down"), delay=0.0):
        self.seen, self.fail_times, self.error, self.delay = [], fail_times, error, delay

    async def __call__(self, s, msg):
        self.seen.append(msg)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.fail_times:
            self.fail_times -= 1
            raise self.error
        return Snapshot(s.state, s.version + 1), {"status": "ok"}


async def test_messages_are_processed_in_order_and_snapshot_advances():
    p = FakeProcess()
    a = JunctionActor(snap(), p)
    results = await asyncio.gather(*(a.ask(ControllerAck(f"c{i}")) for i in range(5)))
    assert results == [{"status": "ok"}] * 5
    assert [m.command_id for m in p.seen] == [f"c{i}" for i in range(5)]
    assert a.snapshot.version == 5
    await a.stop()


async def test_ticks_are_coalesced():
    p = FakeProcess(delay=0.01)
    a = JunctionActor(snap(), p)
    for _ in range(100):
        a.tell(Tick())
    await asyncio.sleep(0.05)
    assert len(p.seen) == 1                        # 100 ticks while busy -> processed once
    a.tell(Tick())
    await asyncio.sleep(0.05)
    assert len(p.seen) == 2                        # flag was reset: the next tick gets through
    await a.stop()


async def test_told_message_is_redelivered_after_a_storage_outage(monkeypatch):
    monkeypatch.setattr(actor_module, "RETRY_MAX_DELAY_S", 0.01)
    p = FakeProcess(fail_times=3)
    a = JunctionActor(snap(), p)
    a.tell(TimerFired(TimerKind.YELLOW_DONE, 1))
    for _ in range(100):
        if a.snapshot.version == 1:
            break
        await asyncio.sleep(0.01)
    assert len(p.seen) == 4 and a.snapshot.version == 1     # 3 failures, then applied exactly once
    await a.stop()


async def test_lost_tick_is_not_retried():
    p = FakeProcess(fail_times=1)
    a = JunctionActor(snap(), p)
    a.tell(Tick())
    await asyncio.sleep(0.6)
    assert len(p.seen) == 1                        # next tick comes anyway in 1s
    await a.stop()


async def test_ask_maps_storage_failure_and_domain_errors():
    a = JunctionActor(snap(), FakeProcess(fail_times=1))
    with pytest.raises(Unavailable) as e:
        await a.ask(ControllerAck())
    assert e.value.code == "STORAGE_UNAVAILABLE"
    await a.stop()
    b = JunctionActor(snap(), FakeProcess(fail_times=1, error=CommandRejected("X", "no")))
    with pytest.raises(CommandRejected):
        await b.ask(ControllerAck())
    assert await b.ask(ControllerAck()) == {"status": "ok"}  # still alive
    await b.stop()


async def test_ask_timeout_does_not_break_the_actor():
    a = JunctionActor(snap(), FakeProcess(delay=0.2), ask_timeout_s=0.05)
    with pytest.raises(Unavailable) as e:
        await a.ask(ControllerAck())
    assert e.value.code == "JUNCTION_TIMEOUT"
    await asyncio.sleep(0.25)                      # the slow message completes; settling it must not crash
    a._ask_timeout_s = 1
    assert await a.ask(ControllerAck()) == {"status": "ok"}
    await a.stop()


async def test_bug_in_process_does_not_kill_the_worker():
    a = JunctionActor(snap(), FakeProcess(fail_times=1, error=ZeroDivisionError()))
    with pytest.raises(ZeroDivisionError):
        await a.ask(ControllerAck())
    assert await a.ask(ControllerAck()) == {"status": "ok"}
    await a.stop()


async def test_after_stop_tell_is_ignored_and_ask_is_unavailable():
    p = FakeProcess()
    a = JunctionActor(snap(), p)
    await a.stop()
    a.tell(ControllerAck())
    with pytest.raises(Unavailable):
        await a.ask(ControllerAck())
    assert p.seen == []


async def test_told_message_is_redelivered_after_unavailable(monkeypatch):
    monkeypatch.setattr(actor_module, "RETRY_MAX_DELAY_S", 0.01)
    p = FakeProcess(fail_times=2, error=Unavailable("CONCURRENT_UPDATE", "busy"))
    a = JunctionActor(snap(), p)
    a.tell(ControllerAck("c1"))
    for _ in range(100):
        if a.snapshot.version == 1:
            break
        await asyncio.sleep(0.01)
    assert len(p.seen) == 3 and a.snapshot.version == 1
    await a.stop()


async def test_data_error_is_a_bug_not_an_outage(monkeypatch):
    """The DB refusing a VALUE must not be retried forever as if the DB were down."""
    import asyncpg
    monkeypatch.setattr(actor_module, "RETRY_MAX_DELAY_S", 0.01)
    p = FakeProcess(fail_times=1, error=asyncpg.DataError("bad value"))
    a = JunctionActor(snap(), p)
    a.tell(ControllerAck("c1"))
    await asyncio.sleep(0.1)
    assert len(p.seen) == 1                        # not re-delivered
    with pytest.raises(asyncpg.DataError):
        b = JunctionActor(snap(), FakeProcess(fail_times=1, error=asyncpg.DataError("bad")))
        await b.ask(ControllerAck())
    await a.stop()
    await b.stop()
