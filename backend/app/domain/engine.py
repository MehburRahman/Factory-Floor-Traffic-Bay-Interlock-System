"""The engine: decide(state, message, now) -> Decision.

Pure function. No I/O, no clock (`now` is passed in), no randomness (command ids are a counter).
Same inputs -> same outputs, which is what makes every test below deterministic and instant.

Golden rule for every handler: if NOTHING changes, return the ORIGINAL state object (never a
no-op `replace()` copy). The service uses `decision.state is prev` to skip the database.

Light cycle (each arrow = send command, wait for ACK, only then believe it):

    GREEN(G) --start_transition--> YELLOW(G) --yellow_s--> ALL_RED --all_red_s--> GREEN(target)
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from . import scheduler
from .effects import AuditEntry, Decision, Effect, ScheduleTimer, SendToController
from .enums import (AUTO_RESUME_REASONS, SAFE_MODES, ControllerStatus, Direction, Mode, Signal, Stage, TelemetryType,
                    TimerKind, VehicleType)
from .errors import CommandRejected, InvalidInput
from .messages import (ControllerAck, ControllerNack, ControllerOffline, ManualGreenRequest, Message,
                       Recover, Reset, ReturnToAutomatic, Telemetry, Tick, TimerFired)
from .models import (EmergencyRequest, JunctionState, ManualOverride, PendingCommand, SeqMark, Vehicle,
                     signals_for)

DEFAULT_MANUAL_S = 60.0

# --------------------------------------------------------------------------------------------
# A tiny builder used inside ONE decide() call. The state itself stays immutable; the builder
# just collects the new state + audit entries + effects and turns them into a Decision.
# --------------------------------------------------------------------------------------------
class _Step:
    __slots__ = ("state", "audit", "effects", "result")

    def __init__(self, state: JunctionState):
        self.state = state
        self.audit: list[AuditEntry] = []
        self.effects: list[Effect] = []
        self.result: dict[str, Any] = {}

    def set(self, **changes: Any) -> None:
        self.state = replace(self.state, **changes)

    def log(self, event_type: str, /, *, actor: str = "system", direction: Direction | None = None,
            **details: Any) -> None:
        self.audit.append(AuditEntry(event_type, actor, direction, details))

    def done(self) -> Decision:
        return Decision(self.state, tuple(self.audit), tuple(self.effects), dict(self.result))


def _elapsed(state: JunctionState, now: datetime) -> float:
    return (now - state.stage_started_at).total_seconds() if state.stage_started_at else 0.0


# --------------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------------
def decide(state: JunctionState, msg: Message, now: datetime) -> Decision:
    match msg:
        case Telemetry():
            return _on_telemetry(state, msg, now)
        case Tick():
            return _on_tick(state, now)
        case ManualGreenRequest():
            return _on_manual(state, msg, now)
        case ReturnToAutomatic():
            return _on_return_to_automatic(state, msg, now)
        case ControllerAck():
            return _on_ack(state, msg, now)
        case ControllerNack():
            return _on_nack(state, msg, now)
        case ControllerOffline():
            return _on_offline(state, msg, now)
        case TimerFired():
            return _on_timer(state, msg, now)
        case Recover():
            return _on_recover(state, msg, now)
        case Reset():
            return _on_reset(state, msg, now)
    raise TypeError(f"Unhandled message type: {type(msg).__name__}")


# --------------------------------------------------------------------------------------------
# Building blocks
# --------------------------------------------------------------------------------------------
def _command(s: _Step, stage: Stage, group: str | None, now: datetime) -> None:
    """Change DESIRED and tell the controller. ACTUAL is untouched until the ACK arrives."""
    st, cfg = s.state, s.state.config
    group = group if stage != Stage.ALL_RED else None
    n = st.command_seq + 1
    command_id = f"{st.junction_id}-c{n}"
    s.set(command_seq=n, desired_stage=stage, desired_group=group,
          controller_status=ControllerStatus.WAITING_ACK,
          pending=PendingCommand(command_id, stage, group, now,
                                 now + timedelta(seconds=cfg.ack_timeout_s)))
    s.effects.append(SendToController(command_id, stage, group, signals_for(cfg, stage, group)))
    # The ACK-timeout timer is keyed by command_id: a late timer for an old command is ignored.
    s.effects.append(ScheduleTimer(TimerKind.ACK_TIMEOUT, cfg.ack_timeout_s, st.transition_id, command_id))
    s.log("COMMAND_SENT", command_id=command_id, stage=stage, group=group)


def _set_mode(s: _Step, mode: Mode, reason: str | None = None) -> None:
    cur = s.state
    if cur.mode == mode and cur.degraded_reason == reason:
        return
    s.set(mode=mode, degraded_reason=reason)
    s.log("MODE_CHANGED", **{"from": cur.mode, "to": mode, "reason": reason})


def _enter_safe_mode(s: _Step, mode: Mode, reason: str, now: datetime, *,
                     lamps_unknown: bool, send_all_red: bool) -> None:
    """Go to DEGRADED/FAIL_SAFE: desire ALL_RED, cancel manual, invalidate every running timer."""
    if mode == Mode.DEGRADED and s.state.mode == Mode.FAIL_SAFE:
        mode, reason = Mode.FAIL_SAFE, s.state.degraded_reason      # never downgrade FAIL_SAFE
    _set_mode(s, mode, reason)
    if s.state.manual is not None:
        s.log("MANUAL_CANCELLED", reason=reason, operator_id=s.state.manual.operator_id)
        s.set(manual=None)
    if s.state.emergencies and s.state.emergencies[0].served_from is not None:
        # Emergencies are REMEMBERED in safe modes but not served (safety beats priority);
        # the hold timer pauses and restarts when the junction recovers.
        s.set(emergencies=_with_head(s.state.emergencies, served_from=None))
    changes: dict[str, Any] = dict(
        transition_id=s.state.transition_id + 1,   # every pending YELLOW_DONE/ALL_RED_DONE is now stale
        pending=None, desired_stage=Stage.ALL_RED, desired_group=None)
    if lamps_unknown:
        changes.update(actual_stage=None, actual_group=None, stage_started_at=None)
    s.set(**changes)
    if send_all_red:
        _command(s, Stage.ALL_RED, None, now)


def _next_green_group(state: JunctionState, now: datetime) -> str:
    """Which group gets green after ALL_RED:
       1. the active emergency's group   (RETARGET: an emergency that arrived mid-transition wins here,
                                          after the full YELLOW + ALL_RED — clearance is never cut)
       2. the chosen target (scheduler / manual)
       3. after recovery, with no target: the group the scheduler rates best right now."""
    if state.mode == Mode.EMERGENCY and state.emergencies:
        return state.emergencies[0].group
    if state.target_group in state.config.phase_groups:
        return state.target_group
    return scheduler.best_group(state, now)


def start_transition(state: JunctionState, target: str, now: datetime, *,
                     reason: str, actor: str = "system") -> Decision:
    """The ONLY way to change which group is green. Used by scheduler, manual and emergency."""
    s = _Step(state)
    _begin_transition(s, target, now, reason=reason, actor=actor)
    return s.done()


def _require_stable_green(st: JunctionState) -> None:
    if not st.is_stable_green:
        raise CommandRejected(
            "TRANSITION_IN_PROGRESS",
            "A signal change is already in progress; wait until the junction is stable green.",
            {"desired_stage": st.desired_stage, "actual_stage": st.actual_stage,
             "pending_command": st.pending.command_id if st.pending else None, "mode": st.mode})


def _begin_transition(s: _Step, target: str, now: datetime, *, reason: str, actor: str,
                      **details: Any) -> None:
    st = s.state
    if target not in st.config.phase_groups:
        raise InvalidInput("UNKNOWN_GROUP", f"Phase group {target!r} does not exist.")
    _require_stable_green(st)
    if target == st.actual_group:
        return                                          # already green: nothing to do
    s.set(target_group=target)
    s.log("TRANSITION_STARTED", actor=actor, reason=reason, **{"from": st.actual_group, "to": target}, **details)
    _command(s, Stage.YELLOW, st.actual_group, now)


# --------------------------------------------------------------------------------------------
# Telemetry: vehicles arriving / clearing
# --------------------------------------------------------------------------------------------
def _find_vehicle(state: JunctionState, vehicle_id: str) -> Direction | None:
    for d, q in state.queues.items():
        if any(v.vehicle_id == vehicle_id for v in q):
            return d
    return None


def _without(queue: tuple[Vehicle, ...], vehicle_id: str) -> tuple[Vehicle, ...]:
    return tuple(v for v in queue if v.vehicle_id != vehicle_id)


def _pruned_last_seq(state: JunctionState, now: datetime) -> dict[str, SeqMark]:
    """Forget vehicles that left more than seq_memory_s ago: the state is rewritten on every save,
    so it must stay small (C8). Trade-off: an event delayed longer than that is treated as new."""
    keep_s = state.config.seq_memory_s
    queued = {v.vehicle_id for q in state.queues.values() for v in q}
    return {vid: m for vid, m in state.last_seq.items()
            if vid in queued or (now - m.seen_at).total_seconds() < keep_s}


def _on_telemetry(state: JunctionState, msg: Telemetry, now: datetime) -> Decision:
    """Event_id de-duplication happens BEFORE this, in the service (needs the DB, survives restarts).
    Here: ordering per vehicle (sequence_no) and list-based queues that can never go negative."""
    # The domain defends itself: the API validates too, but other adapters (e.g. MQTT) may not.
    _require_id("event_id", msg.event_id, "INVALID_TELEMETRY")
    _require_id("vehicle_id", msg.vehicle_id, "INVALID_TELEMETRY")
    if msg.sequence_no < 0:
        raise InvalidInput("INVALID_TELEMETRY", "sequence_no must be >= 0.")
    if state.config.group_of(msg.direction) is None:
        raise InvalidInput("UNKNOWN_DIRECTION",
                           f"Junction {state.junction_id} has no {msg.direction} approach.",
                           {"configured_directions": list(state.config.directions)})
    info = dict(event_id=msg.event_id, telemetry_type=msg.event_type, vehicle_id=msg.vehicle_id,
                vehicle_type=msg.vehicle_type, sequence_no=msg.sequence_no)
    s = _Step(state)

    mark = state.last_seq.get(msg.vehicle_id)
    if mark is not None and msg.sequence_no <= mark.seq:
        # Older than (or equal to) something we already applied for this vehicle -> ignore.
        # This is what stops a late ARRIVED(4) re-queuing a vehicle after CLEARED(5).
        s.log("TELEMETRY_STALE", actor="sensor", direction=msg.direction, last_seen_seq=mark.seq, **info)
        s.result = {"status": "stale_ignored"}
        return s.done()

    last_seq = _pruned_last_seq(state, now)
    last_seq[msg.vehicle_id] = SeqMark(msg.sequence_no, now)
    s.set(last_seq=last_seq)
    s.result = {"status": "accepted"}

    if msg.vehicle_type == VehicleType.EMERGENCY or _emergency_index(state, msg.vehicle_id) is not None:
        if msg.event_type == TelemetryType.VEHICLE_ARRIVED:
            _emergency_arrived(s, msg, now, info)
        else:
            _emergency_cleared(s, msg, now, info)
        return s.done()

    where = _find_vehicle(state, msg.vehicle_id)
    queues = dict(state.queues)

    if msg.event_type == TelemetryType.VEHICLE_ARRIVED:
        if where == msg.direction:
            s.log("VEHICLE_ALREADY_QUEUED", actor="sensor", direction=msg.direction, **info)
        else:
            if where is not None:          # reported on another approach: move it, never duplicate
                queues[where] = _without(queues[where], msg.vehicle_id)
            queues[msg.direction] = queues[msg.direction] + (
                Vehicle(msg.vehicle_id, msg.vehicle_type, msg.direction, now),)
            s.set(queues=queues)
            s.log("VEHICLE_ARRIVED", actor="sensor", direction=msg.direction, moved_from=where, **info)
    else:  # VEHICLE_CLEARED
        if where is None:
            s.log("CLEAR_UNKNOWN_VEHICLE", actor="sensor", direction=msg.direction, **info)
        else:
            vehicle = next(v for v in queues[where] if v.vehicle_id == msg.vehicle_id)
            queues[where] = _without(queues[where], msg.vehicle_id)
            s.set(queues=queues)
            signal = state.actual_signals.get(where)          # None = lamps unknown
            s.log("VEHICLE_CLEARED", actor="sensor", direction=where, signal_at_clear=signal,
                  waited_s=round((now - vehicle.arrived_at).total_seconds(), 1), **info)
            if signal == Signal.RED:
                # Sensors report reality, so we cannot refuse it — but a crossing on a confirmed
                # red is a safety incident and gets its own, filterable audit entry.
                s.log("RED_LIGHT_VIOLATION", actor="sensor", direction=where, **info)

    s.result = {"status": "accepted"}
    return s.done()


# --------------------------------------------------------------------------------------------
# Emergency preemption
#   * emergency vehicles live ONLY in the `emergencies` FIFO, never in the normal queues
#     (a lost CLEARED would otherwise leave a priority-100 ghost that distorts the scheduler)
#   * [0] is the active one; conflicting emergencies are served first come, first served
# --------------------------------------------------------------------------------------------
def _emergency_index(state: JunctionState, vehicle_id: str) -> int | None:
    return next((i for i, e in enumerate(state.emergencies) if e.vehicle_id == vehicle_id), None)


def _with_head(emergencies: tuple[EmergencyRequest, ...], **changes: Any) -> tuple[EmergencyRequest, ...]:
    return (replace(emergencies[0], **changes),) + emergencies[1:]


def _emergency_arrived(s: _Step, msg: Telemetry, now: datetime, info: dict) -> None:
    st = s.state
    group = st.config.group_of(msg.direction)
    idx = _emergency_index(st, msg.vehicle_id)
    if idx is not None and st.emergencies[idx].direction == msg.direction:
        s.log("EMERGENCY_ALREADY_KNOWN", actor="sensor", direction=msg.direction, **info)
        return
    where = _find_vehicle(st, msg.vehicle_id)            # was it queued as a normal vehicle before?
    if where is not None:
        s.set(queues={**st.queues, where: _without(st.queues[where], msg.vehicle_id)})
    request = EmergencyRequest(msg.vehicle_id, msg.direction, group, now)
    if idx is not None:                                   # same vehicle, other approach: keep its place
        old = st.emergencies[idx]
        request = replace(request, requested_at=old.requested_at,
                          served_from=old.served_from if old.group == group else None)
        fifo = st.emergencies[:idx] + (request,) + st.emergencies[idx + 1:]
    else:
        fifo = st.emergencies + (request,)
    s.set(emergencies=fifo)

    if st.mode in SAFE_MODES:
        # Safety beats priority: remember it, but never grant green in DEGRADED / FAIL_SAFE.
        s.log("EMERGENCY_BLOCKED_SAFE_MODE", actor="sensor", direction=msg.direction, group=group,
              mode=st.mode, **info)
        return
    if idx is not None:
        s.log("EMERGENCY_REROUTED", actor="sensor", direction=msg.direction, group=group,
              previous_direction=st.emergencies[idx].direction, **info)
    elif fifo[0].vehicle_id == msg.vehicle_id and st.mode != Mode.EMERGENCY:
        s.log("EMERGENCY_PREEMPT", actor="sensor", direction=msg.direction, group=group, **info)
        if st.manual is not None:
            s.log("MANUAL_CANCELLED_BY_EMERGENCY", actor="system", operator_id=st.manual.operator_id,
                  group=st.manual.group)
            s.set(manual=None)
        _set_mode(s, Mode.EMERGENCY)
    else:
        s.log("EMERGENCY_QUEUED", actor="sensor", direction=msg.direction, group=group,
              position=next(i for i, e in enumerate(fifo) if e.vehicle_id == msg.vehicle_id) + 1, **info)
    _serve_emergency(s, now)


def _emergency_cleared(s: _Step, msg: Telemetry, now: datetime, info: dict) -> None:
    st = s.state
    idx = _emergency_index(st, msg.vehicle_id)
    if idx is None:
        s.log("CLEAR_UNKNOWN_VEHICLE", actor="sensor", direction=msg.direction, **info)
        return
    gone = st.emergencies[idx]
    s.set(emergencies=st.emergencies[:idx] + st.emergencies[idx + 1:])
    s.log("EMERGENCY_CLEARED", actor="sensor", direction=gone.direction, group=gone.group,
          held_s=round((now - gone.served_from).total_seconds(), 1) if gone.served_from else None, **info)
    if idx == 0 and st.mode == Mode.EMERGENCY:
        _after_active_emergency(s, now)


def _after_active_emergency(s: _Step, now: datetime) -> None:
    """The active emergency is gone: serve the next one, or return to AUTOMATIC (never to MANUAL)."""
    if s.state.emergencies:
        nxt = s.state.emergencies[0]
        s.log("EMERGENCY_NEXT", direction=nxt.direction, group=nxt.group, vehicle_id=nxt.vehicle_id)
        _serve_emergency(s, now)
    else:
        _set_mode(s, Mode.AUTOMATIC)


def _serve_emergency(s: _Step, now: datetime) -> None:
    """Drive the junction toward the active emergency's group. Called on arrival, tick and green ACK."""
    st = s.state
    if st.mode != Mode.EMERGENCY or not st.emergencies:
        return
    head = st.emergencies[0]
    if head.served_from is None:
        s.set(emergencies=_with_head(st.emergencies, served_from=now))
    st = s.state
    if st.is_stable_green and st.actual_group != head.group:
        # Immediately — min_green is ignored for emergencies; YELLOW and ALL_RED are NOT.
        _begin_transition(s, head.group, now, reason="EMERGENCY", actor="system",
                          vehicle_id=head.vehicle_id)
    elif st.desired_stage != Stage.GREEN and st.target_group != head.group:
        # A clearance (YELLOW / ALL_RED) is running toward another group: it finishes in full, then
        # green goes to the emergency. Record the new target NOW so state + UI tell the truth.
        s.log("EMERGENCY_RETARGET", vehicle_id=head.vehicle_id,
              **{"from": st.target_group, "to": head.group})
        s.set(target_group=head.group)
    # Otherwise: already green for it (hold), or GREEN for another group is in flight and the
    # green ACK handler starts the next transition immediately.


def _resume_mode(s: _Step, now: datetime) -> None:
    """Leaving a safe mode: straight into EMERGENCY if one is waiting, else AUTOMATIC."""
    if s.state.emergencies:
        _set_mode(s, Mode.EMERGENCY)
        head = s.state.emergencies[0]
        s.log("EMERGENCY_PREEMPT", direction=head.direction, group=head.group,
              vehicle_id=head.vehicle_id, resumed_after_safe_mode=True)
        s.set(emergencies=_with_head(s.state.emergencies, served_from=now))
    else:
        _set_mode(s, Mode.AUTOMATIC)


# --------------------------------------------------------------------------------------------
# Manual override (operators send INTENT; the engine decides how to get there safely)
# --------------------------------------------------------------------------------------------
def _on_manual(state: JunctionState, msg: ManualGreenRequest, now: datetime) -> Decision:
    cfg = state.config
    group = cfg.group_of(msg.direction)
    if group is None:
        raise InvalidInput("UNKNOWN_DIRECTION", f"Junction {state.junction_id} has no {msg.direction} approach.")
    _require_operator(msg.operator_id)
    _require_id("request_id", msg.request_id, "INVALID_COMMAND", optional=True)
    duration = DEFAULT_MANUAL_S if msg.duration_s is None else msg.duration_s
    if not 0 < duration <= cfg.manual_max_s:
        # Rejected, not silently capped: the operator must know how long the override really lasts.
        raise InvalidInput("INVALID_DURATION", f"duration_s must be in (0, {cfg.manual_max_s:g}].")

    m = state.manual
    if msg.request_id and m is not None and m.request_id == msg.request_id:
        if m.group != group:
            raise CommandRejected("IDEMPOTENCY_KEY_REUSED",
                                  "request_id was already used for a different request.",
                                  {"request_id": msg.request_id, "applied_group": m.group, "requested_group": group})
        return Decision(state, result={"status": "duplicate", "message": "Request already applied."})
    if state.mode in SAFE_MODES:
        raise CommandRejected("SAFE_MODE_ACTIVE",
                              f"Junction is {state.mode}; manual green is not allowed until RESET.",
                              {"mode": state.mode, "reason": state.degraded_reason})
    if state.mode == Mode.EMERGENCY:
        head = state.emergencies[0]
        raise CommandRejected("EMERGENCY_ACTIVE", "An emergency vehicle has priority.",
                              {"vehicle_id": head.vehicle_id, "group": head.group})

    expires = now + timedelta(seconds=duration)
    s = _Step(state)
    s.result = {"status": "accepted"}
    if state.mode == Mode.MANUAL and m is not None and m.group == group:
        s.set(manual=replace(m, direction=msg.direction, operator_id=msg.operator_id,
                             expires_at=expires, request_id=msg.request_id))
        s.log("MANUAL_EXTENDED", actor=msg.operator_id, direction=msg.direction, group=group,
              expires_at=expires.isoformat(), previous_operator=m.operator_id)
        s.result = {"status": "extended", "expires_at": expires.isoformat()}
        return s.done()
    _require_stable_green(state)        # 409 TRANSITION_IN_PROGRESS while the lights are changing
    if m is not None:
        # Two operators, conflicting directions: last accepted request wins (A7) — audited.
        s.log("MANUAL_SUPERSEDED", actor=msg.operator_id, previous_operator=m.operator_id,
              previous_group=m.group, new_group=group)
    s.set(manual=ManualOverride(group, msg.direction, msg.operator_id, expires, msg.request_id))
    _set_mode(s, Mode.MANUAL)
    s.log("MANUAL_ACCEPTED", actor=msg.operator_id, direction=msg.direction, group=group,
          duration_s=duration, expires_at=expires.isoformat())
    # min_green is NOT applied to operators (their call); YELLOW + ALL_RED always are.
    _begin_transition(s, group, now, reason="MANUAL", actor=msg.operator_id)
    return s.done()


MAX_ID_LEN = 128
MAX_TEXT_LEN = 500


def _require_id(field: str, value: str | None, code: str, *, optional: bool = False) -> None:
    """Ids end up in the state document and the audit log. Bounded and printable, so a client can
    neither bloat every save (a 1 MB vehicle_id) nor make Postgres reject the row (NUL -> looked
    like a DB outage, 503, retried forever)."""
    if value is None and optional:
        return
    if not value or len(value) > MAX_ID_LEN or not value.isprintable():
        raise InvalidInput(code, f"{field} must be 1-{MAX_ID_LEN} printable characters.", {"field": field})


def _require_text(field: str, value: str) -> None:
    if len(value) > MAX_TEXT_LEN or "\x00" in value:
        raise InvalidInput("INVALID_COMMAND", f"{field} must be at most {MAX_TEXT_LEN} characters, no NUL.",
                           {"field": field})


def _require_operator(operator_id: str) -> None:
    _require_id("operator_id", operator_id, "INVALID_COMMAND")   # it is the actor in the audit log


def _on_return_to_automatic(state: JunctionState, msg: ReturnToAutomatic, now: datetime) -> Decision:
    _require_operator(msg.operator_id)
    if state.mode != Mode.MANUAL:
        return Decision(state, result={"status": "noop", "message": f"Junction is {state.mode}, not MANUAL."})
    s = _Step(state)
    s.log("MANUAL_RELEASED", actor=msg.operator_id, group=state.manual.group)
    s.set(manual=None)
    _set_mode(s, Mode.AUTOMATIC)
    s.result = {"status": "accepted"}
    return s.done()


# --------------------------------------------------------------------------------------------
# Tick (every second): scheduler / manual expiry / emergency drive + timeout
# --------------------------------------------------------------------------------------------
WATCHDOG_GRACE_S = 1.0


def _overdue_timer(state: JunctionState, now: datetime) -> TimerFired | None:
    """Backstop for a LOST timer (crash between commit and scheduling, dropped message, bug).
    A tick that finds a deadline clearly past acts as if that timer had fired late. The grace period
    means the real timer always wins in normal operation, and late can never shorten a clearance."""
    p = state.pending
    if p is not None:              # an unanswered command is a timeout in every mode
        if (now - p.deadline).total_seconds() >= WATCHDOG_GRACE_S:
            return TimerFired(TimerKind.ACK_TIMEOUT, state.transition_id, p.command_id)
        return None
    # Stage timers only where a timer is supposed to be running: normal modes, or the recovery all-red.
    # (In FAIL_SAFE / controller-DEGRADED the junction deliberately waits for an operator.)
    recovering = (state.mode == Mode.DEGRADED and state.degraded_reason in AUTO_RESUME_REASONS
                  and state.actual_stage == Stage.ALL_RED)
    if state.mode in SAFE_MODES and not recovering:
        return None
    if state.actual_stage == Stage.YELLOW:
        kind, duration = TimerKind.YELLOW_DONE, state.config.yellow_s
    elif state.actual_stage == Stage.ALL_RED:
        kind, duration = TimerKind.ALL_RED_DONE, state.all_red_hold_s
    else:
        return None
    if _elapsed(state, now) >= duration + WATCHDOG_GRACE_S:
        return TimerFired(kind, state.transition_id)
    return None


def _on_tick(state: JunctionState, now: datetime) -> Decision:
    # Most ticks end in one of the early returns with the SAME object -> no database write.
    overdue = _overdue_timer(state, now)
    if overdue is not None:
        d = _on_timer(state, overdue, now)
        if d.state is not state:
            return Decision(d.state, (AuditEntry("WATCHDOG_FIRED", details={"timer": overdue.kind}),) + d.audit,
                            d.effects, d.result)
    if state.mode == Mode.EMERGENCY:
        return _tick_emergency(state, now)
    if state.mode == Mode.MANUAL:
        if now < state.manual.expires_at:
            return Decision(state)
        s = _Step(state)
        s.log("MANUAL_EXPIRED", operator_id=state.manual.operator_id, group=state.manual.group)
        s.set(manual=None)
        _set_mode(s, Mode.AUTOMATIC)
        return s.done()                  # the scheduler takes over from the next tick
    if state.mode != Mode.AUTOMATIC or not state.is_stable_green:
        return Decision(state)
    switch = scheduler.pick_switch(state, now)
    if switch is None:
        return Decision(state)
    s = _Step(state)
    _begin_transition(s, switch.group, now, reason=switch.reason, actor="scheduler",
                      scores={g: gs.as_audit() for g, gs in switch.scores.items()})
    return s.done()


def _tick_emergency(state: JunctionState, now: datetime) -> Decision:
    head = state.emergencies[0]
    s = _Step(state)
    if head.served_from is not None and (now - head.served_from).total_seconds() > state.config.emergency_max_s:
        # CLEARED never came (lost sensor event?): stop holding the junction hostage (A8).
        s.set(emergencies=state.emergencies[1:])
        s.log("EMERGENCY_TIMEOUT", direction=head.direction, group=head.group, vehicle_id=head.vehicle_id,
              held_s=round((now - head.served_from).total_seconds(), 1))
        _after_active_emergency(s, now)
    else:
        _serve_emergency(s, now)         # usually a no-op -> same object, no DB write
    return s.done()


# --------------------------------------------------------------------------------------------
# Controller replies
# --------------------------------------------------------------------------------------------
def _matches_pending(state: JunctionState, command_id: str | None) -> bool:
    p = state.pending
    return p is not None and (command_id is None or command_id == p.command_id)


def _stale_reply(state: JunctionState, kind: str, command_id: str | None) -> Decision:
    s = _Step(state)          # state unchanged; only an audit line is written
    s.log(kind, actor="controller", command_id=command_id,
          pending_command=state.pending.command_id if state.pending else None)
    s.result = {"status": "stale_ignored"}
    return s.done()


def _on_ack(state: JunctionState, msg: ControllerAck, now: datetime) -> Decision:
    _require_id("command_id", msg.command_id, "INVALID_COMMAND", optional=True)
    if not _matches_pending(state, msg.command_id):
        return _stale_reply(state, "STALE_ACK", msg.command_id)
    p, cfg = state.pending, state.config
    s = _Step(state)
    # The ONLY place where ACTUAL changes to a known value: desired is now confirmed.
    s.set(actual_stage=p.stage, actual_group=p.group, pending=None,
          controller_status=ControllerStatus.ONLINE, stage_started_at=now,
          transition_id=state.transition_id + 1)
    s.log("STAGE_CONFIRMED", actor="controller", command_id=p.command_id, stage=p.stage, group=p.group)
    tid = s.state.transition_id
    # Stage timers start on ACK, not on send (assumption A3): yellow is only "on" once confirmed.
    if p.stage == Stage.YELLOW:
        s.effects.append(ScheduleTimer(TimerKind.YELLOW_DONE, cfg.yellow_s, tid))
    elif p.stage == Stage.ALL_RED:
        s.effects.append(ScheduleTimer(TimerKind.ALL_RED_DONE, s.state.all_red_hold_s, tid))
    else:  # GREEN reached: the transition is complete
        s.set(target_group=None)
        _serve_emergency(s, now)   # emergency arrived while this green was being commanded -> go now
    return s.done()


def _on_nack(state: JunctionState, msg: ControllerNack, now: datetime) -> Decision:
    _require_id("command_id", msg.command_id, "INVALID_COMMAND", optional=True)
    _require_text("reason", msg.reason)
    if not _matches_pending(state, msg.command_id):
        return _stale_reply(state, "STALE_NACK", msg.command_id)
    p = state.pending
    s = _Step(state)
    s.set(controller_status=ControllerStatus.NACKED)
    s.log("CONTROLLER_NACK", actor="controller", command_id=p.command_id, stage=p.stage, reason=msg.reason)
    # A NACK means "I refused", so the lamps did NOT change: actual stays known.
    # If the refused command was already ALL_RED, do not resend (no endless NACK loop) -> RESET.
    _enter_safe_mode(s, Mode.DEGRADED, "CONTROLLER_NACK", now,
                     lamps_unknown=False, send_all_red=p.stage != Stage.ALL_RED)
    return s.done()


def _on_offline(state: JunctionState, msg: ControllerOffline, now: datetime) -> Decision:
    _require_text("reason", msg.reason)
    if (state.controller_status == ControllerStatus.OFFLINE and state.mode == Mode.FAIL_SAFE
            and state.pending is None):
        return Decision(state)        # idempotent: a repeated OFFLINE report changes nothing
    s = _Step(state)
    s.set(controller_status=ControllerStatus.OFFLINE)
    s.log("CONTROLLER_OFFLINE", actor="controller", reason=msg.reason)
    # We cannot talk to it, so no command; we no longer know the lamps. The PLC's own hardware
    # conflict monitor takes over (assumption A6). Leaving FAIL_SAFE requires an operator RESET.
    _enter_safe_mode(s, Mode.FAIL_SAFE, "CONTROLLER_OFFLINE", now, lamps_unknown=True, send_all_red=False)
    return s.done()


# --------------------------------------------------------------------------------------------
# Timers
# --------------------------------------------------------------------------------------------
def _on_timer(state: JunctionState, msg: TimerFired, now: datetime) -> Decision:
    cfg = state.config

    if msg.kind == TimerKind.ACK_TIMEOUT:
        if state.pending is None or state.pending.command_id != msg.command_id:
            return Decision(state)                         # ACK arrived in time: timer is stale
        p = state.pending
        s = _Step(state)
        s.set(controller_status=ControllerStatus.TIMED_OUT)
        s.log("CONTROLLER_TIMEOUT", actor="controller", command_id=p.command_id, stage=p.stage)
        # No answer = we do not know whether the lamps changed -> actual becomes UNKNOWN.
        _enter_safe_mode(s, Mode.DEGRADED, "ACK_TIMEOUT", now,
                         lamps_unknown=True, send_all_red=p.stage != Stage.ALL_RED)
        return s.done()

    # Stage timers: valid only for the exact stage they were started for.
    expected = Stage.YELLOW if msg.kind == TimerKind.YELLOW_DONE else Stage.ALL_RED
    if (msg.transition_id != state.transition_id or state.actual_stage != expected
            or state.pending is not None):
        return Decision(state)                             # stale timer -> ignore, no DB write

    duration = cfg.yellow_s if expected == Stage.YELLOW else state.all_red_hold_s
    remaining = duration - _elapsed(state, now)
    if remaining > 0:
        # Fired early (timer clock vs wall clock jitter): never shorten a clearance, re-arm instead.
        return Decision(state, effects=(ScheduleTimer(msg.kind, remaining, state.transition_id),))

    s = _Step(state)
    if expected == Stage.YELLOW:
        _command(s, Stage.ALL_RED, None, now)
        return s.done()

    # ALL_RED_DONE: the junction has been confirmed all-red for >= all_red_hold_s.
    if state.mode in SAFE_MODES:
        if state.mode == Mode.DEGRADED and state.degraded_reason in AUTO_RESUME_REASONS:
            s.log("RECOVERY_COMPLETED", reason=state.degraded_reason)
            _resume_mode(s, now)
        else:
            return Decision(state)                         # stay all red until operator RESET
    _command(s, Stage.GREEN, _next_green_group(s.state, now), now)
    return s.done()


# --------------------------------------------------------------------------------------------
# Boot recovery and operator reset
# --------------------------------------------------------------------------------------------
def _on_recover(state: JunctionState, msg: Recover, now: datetime) -> Decision:
    """Boot / creation: we cannot know what the lamps show, so re-sync through ALL_RED.
    A junction that was waiting for an operator (FAIL_SAFE, or DEGRADED by the controller)
    keeps waiting — a restart must never silently clear a fault."""
    keep = state.mode == Mode.FAIL_SAFE or (
        state.mode == Mode.DEGRADED and state.degraded_reason not in AUTO_RESUME_REASONS)
    mode, reason = (state.mode, state.degraded_reason) if keep else (Mode.DEGRADED, msg.reason)
    s = _Step(state)
    s.log("RECOVERY_STARTED", reason=msg.reason, previous_mode=state.mode,
          previous_actual_stage=state.actual_stage)
    _enter_safe_mode(s, mode, reason, now, lamps_unknown=True, send_all_red=True)
    return s.done()


def _on_reset(state: JunctionState, msg: Reset, now: datetime) -> Decision:
    _require_operator(msg.operator_id)
    if state.mode not in SAFE_MODES:
        return Decision(state, result={"status": "noop", "message": "Junction is not in DEGRADED/FAIL_SAFE."})
    if state.mode == Mode.DEGRADED and state.degraded_reason in AUTO_RESUME_REASONS:
        return Decision(state, result={"status": "noop", "message": "Re-synchronisation already in progress."})
    s = _Step(state)
    s.log("RESET_REQUESTED", actor=msg.operator_id, previous_mode=state.mode,
          previous_reason=state.degraded_reason)
    # FAIL_SAFE -> DEGRADED(OPERATOR_RESET): resumes AUTOMATIC only after the controller ACKs the
    # ALL_RED we send now (that ACK is the proof it is back online) + yellow_s + all_red_s (C27).
    _set_mode(s, Mode.DEGRADED, "OPERATOR_RESET")
    _enter_safe_mode(s, Mode.DEGRADED, "OPERATOR_RESET", now, lamps_unknown=False, send_all_red=True)
    return s.done()


def fail_safe_decision(prev: JunctionState, reason: str, now: datetime) -> Decision:
    """Used by the service when assert_safe() rejects a computed state: discard it and go FAIL_SAFE."""
    s = _Step(prev)
    s.log("INVARIANT_VIOLATION", reason=reason)
    _enter_safe_mode(s, Mode.FAIL_SAFE, "INVARIANT_VIOLATION", now, lamps_unknown=True, send_all_red=True)
    return s.done()
