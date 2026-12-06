"""Shared test helpers. Every test drives the REAL engine; nothing is mocked."""
from datetime import UTC, datetime, timedelta

from app.domain.effects import Decision, ScheduleTimer, SendToController
from app.domain.engine import decide, start_transition
from app.domain.enums import Direction as D, TelemetryType, TimerKind, VehicleType
from app.domain.invariants import assert_safe
from app.domain.messages import ControllerAck, Recover, Telemetry, TimerFired
from app.domain.models import JunctionConfig, JunctionState, initial_state

T0 = datetime(2026, 12, 6, 10, 0, 0, tzinfo=UTC)
CFG = JunctionConfig(phase_groups={"NS": (D.NORTH, D.SOUTH), "EW": (D.EAST, D.WEST)})


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def step(state: JunctionState, msg, now: datetime) -> Decision:
    """What the service will do: decide, then check safety on the result."""
    d = decide(state, msg, now)
    assert_safe(state, d.state, now)
    return d


def sends(d: Decision) -> list[SendToController]:
    return [e for e in d.effects if isinstance(e, SendToController)]


def timers(d: Decision, kind: TimerKind | None = None) -> list[ScheduleTimer]:
    return [e for e in d.effects if isinstance(e, ScheduleTimer) and (kind is None or e.kind == kind)]


def events(d: Decision) -> list[str]:
    return [a.event_type for a in d.audit]


def fire(state: JunctionState, kind: TimerKind, now: datetime) -> Decision:
    return step(state, TimerFired(kind, state.transition_id), now)


def boot_to_green(cfg: JunctionConfig = CFG) -> JunctionState:
    """Real start-up path: Recover -> ACK(ALL_RED) -> full recovery clearance (yellow_s + all_red_s, C27)
    -> GREEN cmd -> ACK. Starts at a negative time so it still ends stable GREEN(EW) at t=2.4."""
    ack_at = 2.2 - (cfg.yellow_s + cfg.all_red_s)
    st = initial_state("A", "Junction A", cfg)
    st = step(st, Recover("STARTUP_SYNC"), at(ack_at - 0.2)).state
    st = step(st, ControllerAck(), at(ack_at)).state
    st = fire(st, TimerKind.ALL_RED_DONE, at(2.2)).state
    st = step(st, ControllerAck(), at(2.4)).state
    return st


def telemetry(vehicle_id: str, direction: D, seq: int, *, cleared: bool = False,
              vtype: VehicleType = VehicleType.FORKLIFT, event_id: str | None = None) -> Telemetry:
    kind = TelemetryType.VEHICLE_CLEARED if cleared else TelemetryType.VEHICLE_ARRIVED
    return Telemetry(event_id or f"{vehicle_id}-{seq}", kind, direction, vehicle_id, vtype, seq, T0)


def arrive(state, vehicle_id, direction, now, *, vtype=VehicleType.FORKLIFT, seq=1):
    return step(state, telemetry(vehicle_id, direction, seq, vtype=vtype), now).state


def cycle_to(state: JunctionState, group: str, t: float) -> tuple[JunctionState, float]:
    """Run a full, ACKed transition from stable green to `group`. Returns (state, time of green ACK)."""
    return complete(start_transition(state, group, at(t), reason="test").state, t)


def complete(st: JunctionState, t: float) -> tuple[JunctionState, float]:
    """A YELLOW command was sent at time t: ACK it and run the clearance with exact timings."""
    st = step(st, ControllerAck(), at(t + 0.1)).state
    st = fire(st, TimerKind.YELLOW_DONE, at(t + 5.1)).state
    st = step(st, ControllerAck(), at(t + 5.2)).state
    st = fire(st, TimerKind.ALL_RED_DONE, at(t + 7.2)).state
    st = step(st, ControllerAck(), at(t + 7.3)).state
    return st, t + 7.3
