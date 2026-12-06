"""Randomised tests: thousands of event orderings nobody would write by hand.

1. Chaos fuzz  — random controller faults + random (also stale / out-of-order) traffic + ticks +
                 stale / early timers. Property: every step passes assert_safe, nothing crashes,
                 and the REAL lamp timeline never shows a short yellow or a short all-red.
2. Traffic sim — healthy controller, 15 simulated minutes of traffic. Property: the junction keeps
                 cycling, stays AUTOMATIC, and no vehicle ever waits longer than starvation_s.

Seeds are fixed, so any failure is reproducible: re-run the same seed and print the trace.
"""
import json
import random
from datetime import datetime

import pytest

from app.domain.effects import ScheduleTimer, SendToController
from app.domain.engine import decide, start_transition
from app.domain.enums import SAFE_MODES, Direction as D, Mode, Signal, Stage, TelemetryType, TimerKind, VehicleType
from app.domain.errors import CommandRejected, InvalidInput
from app.domain.invariants import assert_safe
from app.domain.messages import (ControllerAck, ControllerNack, ControllerOffline, ManualGreenRequest,
                                 Recover, Reset, ReturnToAutomatic, Telemetry, Tick, TimerFired)
from app.domain.models import initial_state
from app.infrastructure.codec import state_from_json, state_to_json

from .helpers import CFG, T0, at, boot_to_green

CHAOS_SEEDS = range(600)
VEHICLE_TYPES = (VehicleType.TRUCK, VehicleType.FORKLIFT, VehicleType.EMPLOYEE_VEHICLE)
CHAOS_TYPES = VEHICLE_TYPES * 3 + (VehicleType.EMERGENCY,)        # ~1 in 10 events is an emergency
CHAOS_STEPS = 120


class Sim:
    """Drives the pure engine like the real service would: decide -> assert_safe -> run effects."""

    def __init__(self, state, t: float):
        self.state, self.t = state, t
        self.timers: list[tuple[float, TimerFired]] = []
        self.trace: list[str] = []
        self.lamp_since: tuple[Stage | None, float] = (state.actual_stage, t)
        self.last_send: float | None = None          # when the engine last sent a command
        self.greens: dict[str, int] = {}             # confirmed greens per group
        # intergreen tracking (C27): when did each group's GREEN end, when were the lamps last UNKNOWN
        self.green_end: dict[str, float] = {}
        self.unknown_end: float | None = None

    def apply(self, msg, label: str = "") -> None:
        now: datetime = at(self.t)
        prev = self.state
        try:
            d = msg(prev, now) if callable(msg) else decide(prev, msg, now)
        except (CommandRejected, InvalidInput) as e:      # a refusal is a correct answer, not a bug
            self.trace.append(f"t={self.t:.1f} {label or msg} -> rejected {e.code} (ok)")
            return
        assert_safe(prev, d.state, now)          # raises -> test fails with the trace below
        if d.state is not prev:                  # every state change must be explained in the audit
            assert d.audit, f"state changed without an audit entry ({label or type(msg).__name__})"
            # ...and must survive the trip to Postgres and back exactly (JSONB round-trip, Step 6)
            stored = json.loads(json.dumps(state_to_json(d.state)))
            assert state_from_json(stored, d.state.config) == d.state, "codec round-trip changed the state"
        for a in d.audit:                        # everything must be storable as JSONB (Step 6)
            json.dumps(a.details)
        json.dumps(d.result)
        self._check_lamp_timeline(prev, d.state)
        self.state = d.state
        for e in d.effects:
            if isinstance(e, ScheduleTimer):
                self.timers.append((self.t + e.delay_s, TimerFired(e.kind, e.transition_id, e.command_id)))
            elif isinstance(e, SendToController):
                self.last_send = self.t
        if d.state.actual_stage == Stage.GREEN and prev.actual_stage != Stage.GREEN:
            self.greens[d.state.actual_group] = self.greens.get(d.state.actual_group, 0) + 1
        s = self.state
        self.trace.append(f"t={self.t:.1f} {label or type(msg).__name__} -> {s.mode} "
                          f"desired={s.desired_stage}/{s.desired_group} actual={s.actual_stage}/{s.actual_group}")

    def _check_lamp_timeline(self, prev, new) -> None:
        """Independent of assert_safe: measure what the lamps REALLY showed and for how long."""
        if new.actual_stage == prev.actual_stage and new.actual_group == prev.actual_group:
            return
        since_stage, since_t = self.lamp_since
        lasted = self.t - since_t
        # Intergreen, measured on the REAL lamps in every mode: a green may start only after the full
        # clearance (yellow_s + all_red_s) since any other group's green ended, or since the lamps were
        # unknown (they may have been green). The original plan's recovery broke this (it went green
        # without that clearance); recovery now holds ALL_RED for the full yellow_s + all_red_s first.
        if prev.actual_stage == Stage.GREEN:
            self.green_end[prev.actual_group] = self.t
        if prev.actual_stage is None:
            self.unknown_end = self.t
        if new.actual_stage == Stage.GREEN:
            need = CFG.yellow_s + CFG.all_red_s
            ends = [t for g, t in self.green_end.items() if g != new.actual_group]
            if self.unknown_end is not None:
                ends.append(self.unknown_end)
            for end in ends:
                assert self.t - end >= need - 1e-9, f"intergreen only {self.t - end:.2f}s < {need}s"
        if new.mode not in SAFE_MODES and prev.mode not in SAFE_MODES:
            if since_stage == Stage.YELLOW and new.actual_stage == Stage.ALL_RED:
                assert lasted >= CFG.yellow_s, f"yellow lasted only {lasted:.2f}s"
            if since_stage == Stage.ALL_RED and new.actual_stage == Stage.GREEN:
                assert lasted >= CFG.all_red_s, f"all-red lasted only {lasted:.2f}s"
        self.lamp_since = (new.actual_stage, self.t)

    def fire_due_timers(self) -> None:
        while True:
            due = sorted((x for x in self.timers if x[0] <= self.t), key=lambda x: x[0])
            if not due:
                return
            self.timers.remove(due[0])
            self.apply(due[0][1], f"timer {due[0][1].kind}")


def _telemetry(rnd: random.Random, cleared: bool | None = None) -> Telemetry:
    vid = f"V{rnd.randint(1, 6)}"                       # small pool -> lots of collisions/reorders
    kind = (TelemetryType.VEHICLE_CLEARED if (cleared if cleared is not None else rnd.random() < 0.4)
            else TelemetryType.VEHICLE_ARRIVED)
    return Telemetry(f"e{rnd.random()}", kind, rnd.choice(list(D)), vid,
                     rnd.choice(CHAOS_TYPES), rnd.randint(1, 12), T0)


@pytest.mark.parametrize("seed", CHAOS_SEEDS)
def test_chaos_never_unsafe(seed):
    rnd = random.Random(seed)
    sim = Sim(initial_state("A", "Junction A", CFG), 0.0)
    sim.apply(Recover("STARTUP_SYNC"))
    actions = (["timer"] * 4 + ["ack"] * 5 + ["telemetry"] * 4 + ["tick"] * 3 + ["transition"] * 2
               + ["manual"] * 2 + ["nack", "offline", "reset", "reset", "recover", "ack_wrong",
                                   "old_timer", "early_timer", "return_auto"])
    try:
        for _ in range(CHAOS_STEPS):
            sim.t += rnd.choice([0.05, 0.2, 0.5, 1.0, 3.0])
            match rnd.choice(actions):
                case "timer":       sim.fire_due_timers()
                case "ack":         sim.apply(ControllerAck())
                case "ack_wrong":   sim.apply(ControllerAck("A-c999"), "ACK(wrong id)")
                case "nack":        sim.apply(ControllerNack())
                case "offline":     sim.apply(ControllerOffline())
                case "reset":       sim.apply(Reset("op"))
                case "recover":     sim.apply(Recover())
                case "tick":        sim.apply(Tick())
                case "manual":      sim.apply(ManualGreenRequest(rnd.choice(list(D)), f"op{rnd.randint(1, 3)}",
                                                                 rnd.choice([None, 5, 30, 400]),
                                                                 rnd.choice([None, "r1", "r2"])))
                case "return_auto": sim.apply(ReturnToAutomatic("op1"))
                case "telemetry":   sim.apply(_telemetry(rnd))
                case "transition":
                    g = rnd.choice(["NS", "EW"])
                    sim.apply(lambda s, now: start_transition(s, g, now, reason="fuzz"), f"transition->{g}")
                case "old_timer":
                    sim.apply(TimerFired(rnd.choice(list(TimerKind)),
                                         max(0, sim.state.transition_id - rnd.randint(1, 3)), "A-c1"), "old timer")
                case "early_timer":
                    sim.apply(TimerFired(rnd.choice([TimerKind.YELLOW_DONE, TimerKind.ALL_RED_DONE]),
                                         sim.state.transition_id), "early timer")
    except AssertionError as e:
        pytest.fail(f"seed {seed}: {e}\n" + "\n".join(sim.trace[-12:]))


@pytest.mark.parametrize("seed", range(5))
def test_traffic_simulation_is_live_and_fair(seed):
    """15 min of traffic, healthy controller (ACK after 0.2s), vehicle crosses every 1.5s on green,
    plus an emergency vehicle about every 90s that crosses 1s after its approach turns green."""
    rnd = random.Random(1000 + seed)
    sim = Sim(boot_to_green(), 3.0)
    ack_due: float | None = None
    next_tick, last_cross, n = 4.0, 0.0, 0
    waits: list[float] = []
    responses: list[float] = []                       # emergency arrival -> its lamp confirmed green
    ambulance: tuple[str, D, float] | None = None
    green_since: float | None = None
    end = 3.0 + 15 * 60
    apply = sim.apply

    try:
        while sim.t < end:
            sim.t = round(sim.t + 0.1, 1)
            if sim.last_send is not None:               # healthy controller: ACK 0.2s after ANY send
                ack_due, sim.last_send = sim.last_send + 0.2, None
            if ack_due is not None and sim.t >= ack_due:
                ack_due = None
                apply(ControllerAck())
            sim.fire_due_timers()
            if sim.t >= next_tick:
                next_tick += 1
                apply(Tick())
            for d in D:                                   # ~1 vehicle / 8s per approach
                if rnd.random() < 0.0125:
                    n += 1
                    apply(Telemetry(f"a{n}", TelemetryType.VEHICLE_ARRIVED, d, f"v{n}",
                                    rnd.choice(VEHICLE_TYPES), 1, T0))
            if ambulance is None and rnd.random() < 1 / 900:
                n += 1
                ambulance = (f"amb{n}", rnd.choice(list(D)), sim.t)
                apply(Telemetry(f"a{n}", TelemetryType.VEHICLE_ARRIVED, ambulance[1], ambulance[0],
                                VehicleType.EMERGENCY, 1, T0))
            st = sim.state
            if ambulance is not None and st.actual_signals[ambulance[1]] == Signal.GREEN:
                if green_since is None:
                    green_since = sim.t
                    responses.append(sim.t - ambulance[2])
                elif sim.t - green_since >= 1.0:          # it drives through, sensor reports it
                    apply(Telemetry(f"c{ambulance[0]}", TelemetryType.VEHICLE_CLEARED, ambulance[1],
                                    ambulance[0], VehicleType.EMERGENCY, 2, T0))
                    ambulance, green_since = None, None
            st = sim.state
            if st.actual_stage == Stage.GREEN and sim.t - last_cross >= 1.5:
                last_cross = sim.t
                for d in st.config.phase_groups[st.actual_group]:
                    if st.queues[d]:
                        v = st.queues[d][0]
                        waits.append((at(sim.t) - v.arrived_at).total_seconds())
                        apply(Telemetry(f"c{v.vehicle_id}", TelemetryType.VEHICLE_CLEARED, d,
                                        v.vehicle_id, v.vehicle_type, 2, T0))
            assert sim.state.mode in (Mode.AUTOMATIC, Mode.EMERGENCY), "healthy controller must never degrade"
    except AssertionError as e:
        pytest.fail(f"seed {seed}: {e}\n" + "\n".join(sim.trace[-12:]))

    assert len(waits) > 300                               # traffic really flowed
    assert min(sim.greens.get(g, 0) for g in ("NS", "EW")) >= 10   # both directions served repeatedly
    assert max(waits) < CFG.starvation_s, f"a vehicle waited {max(waits):.0f}s"
    assert len(responses) >= 3, "emergencies really happened"
    # worst case: full yellow + all-red + 3 ACK round-trips + 1 tick — never more
    assert max(responses) <= CFG.yellow_s + CFG.all_red_s + 3 * 0.2 + 1.0, f"emergency waited {max(responses):.1f}s"
