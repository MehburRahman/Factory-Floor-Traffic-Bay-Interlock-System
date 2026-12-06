"""Safety layer 2: assertion. (Layer 1 is construction — see models.signals_for.)

assert_safe(prev, new, now) runs on EVERY new state before it is persisted. If it raises, the new
state is thrown away and the service forces FAIL_SAFE instead. So an unsafe state can never be
saved, never be sent to the controller and never be shown as "real".

Each check below maps to a rule from the brief:
  I1  no conflicting greens                    (desired AND actual, each on its own)
  I1b desired vs actual together               (plan correction C2 — the dangerous combined case)
  I2  GREEN -> YELLOW -> ALL_RED(>= all_red_s) -> GREEN, never GREEN -> GREEN
  I4  actual only changes through a controller ACK of the pending command
  I5  DEGRADED / FAIL_SAFE never command anything but ALL_RED
"""
from __future__ import annotations

from datetime import datetime

from .enums import AUTO_RESUME_REASONS, SAFE_MODES, Mode, Signal, Stage
from .errors import InvariantViolation
from .models import AXIS, JunctionState, signals_for

_LIT = (Stage.GREEN, Stage.YELLOW)


def assert_safe(prev: JunctionState, new: JunctionState, now: datetime) -> None:
    cfg = new.config

    # ---- I1: each side is internally consistent and has at most one green group --------------
    for side, stage, group in (("desired", new.desired_stage, new.desired_group),
                               ("actual", new.actual_stage, new.actual_group)):
        if stage in _LIT and group not in cfg.phase_groups:
            # signals_for() would silently show all-red here; we want the BUG to be loud.
            raise InvariantViolation(f"INVALID_GROUP: {side} {stage} names group {group!r}")
        signals = signals_for(cfg, stage, group)
        green_groups = {g for g, dirs in cfg.phase_groups.items()
                        if any(signals[d] == Signal.GREEN for d in dirs)}
        if len(green_groups) > 1:
            raise InvariantViolation(f"CONFLICTING_GREENS on {side}: {sorted(green_groups)}")
        # I1c: never green on both axes, even inside ONE group (config validation already forbids such
        # a group; this catches a bug or a hand-edited database row).
        green_axes = {AXIS[d] for d, sig in signals.items() if sig == Signal.GREEN}
        if len(green_axes) > 1:
            raise InvariantViolation(f"CROSSING_GREENS on {side}: {sorted(green_axes)}")

    # ---- I1b: desired and actual together -------------------------------------------------------
    # GREEN may only be commanded once the controller has CONFIRMED all red (or it is the same
    # green we already confirmed). This catches desired=GREEN(EW) while actual=GREEN(NS).
    if new.desired_stage == Stage.GREEN:
        same_green = new.actual_stage == Stage.GREEN and new.actual_group == new.desired_group
        if not (new.actual_stage == Stage.ALL_RED or same_green):
            raise InvariantViolation("GREEN_WITHOUT_CONFIRMED_ALL_RED")
    if new.desired_stage == Stage.YELLOW:
        if new.actual_stage not in _LIT or new.actual_group != new.desired_group:
            raise InvariantViolation("YELLOW_WITHOUT_CONFIRMED_GREEN")

    # ---- I2: legal transitions of the desired stage ---------------------------------------------
    before = (prev.desired_stage, prev.desired_group)
    after = (new.desired_stage, new.desired_group)
    if after != before:
        if new.desired_stage == Stage.GREEN:
            if prev.desired_stage != Stage.ALL_RED:
                raise InvariantViolation(f"ILLEGAL_TRANSITION {before} -> {after}: GREEN must follow ALL_RED")
            started = new.stage_started_at
            if started is None or (now - started).total_seconds() < prev.all_red_hold_s:
                raise InvariantViolation(f"ALL_RED_TOO_SHORT (< {prev.all_red_hold_s:g}s)")
        elif new.desired_stage == Stage.YELLOW:
            if before != (Stage.GREEN, new.desired_group):
                raise InvariantViolation(f"ILLEGAL_TRANSITION {before} -> {after}: YELLOW must follow GREEN")
        elif new.mode not in SAFE_MODES:
            # -> ALL_RED as part of the NORMAL cycle: only after a confirmed, full yellow.
            # (-> ALL_RED when entering DEGRADED/FAIL_SAFE is always allowed: it is the fail-safe.)
            if prev.desired_stage != Stage.YELLOW or new.actual_stage != Stage.YELLOW:
                raise InvariantViolation(f"ILLEGAL_TRANSITION {before} -> {after}: ALL_RED must follow YELLOW")
            started = new.stage_started_at
            if started is None or (now - started).total_seconds() < cfg.yellow_s:
                raise InvariantViolation("YELLOW_TOO_SHORT")

    # ---- I4: actual changes only by confirming the previously pending command --------------------
    actual_before = (prev.actual_stage, prev.actual_group)
    actual_after = (new.actual_stage, new.actual_group)
    if actual_after != actual_before and new.actual_stage is not None:   # -> UNKNOWN is always allowed
        p = prev.pending
        if p is None or (p.stage, p.group) != actual_after:
            raise InvariantViolation("ACTUAL_CHANGED_WITHOUT_ACK")

    # ---- pending command must be exactly what we desire ----------------------------------------
    if new.pending is not None and (new.pending.stage, new.pending.group) != after:
        raise InvariantViolation("PENDING_COMMAND_DIFFERS_FROM_DESIRED")

    # ---- I5: safe modes only ever command ALL_RED ----------------------------------------------
    if new.mode in SAFE_MODES and new.desired_stage != Stage.ALL_RED:
        raise InvariantViolation(f"{new.mode}_MUST_BE_ALL_RED")

    # ---- I8: a safe mode is left ONLY through the recovery path ----------------------------------
    # (DEGRADED with an auto-resume reason, after the controller CONFIRMED all-red for all_red_s).
    # FAIL_SAFE -> DEGRADED (operator RESET) stays inside the safe modes and is allowed.
    if prev.mode in SAFE_MODES and new.mode not in SAFE_MODES:
        started = new.stage_started_at
        if (prev.mode != Mode.DEGRADED or prev.degraded_reason not in AUTO_RESUME_REASONS
                or new.actual_stage != Stage.ALL_RED or started is None
                or (now - started).total_seconds() < prev.all_red_hold_s):
            raise InvariantViolation(f"ILLEGAL_SAFE_MODE_EXIT {prev.mode}/{prev.degraded_reason} -> {new.mode}")

    # ---- I7: mode and its data agree (catches "emergency forgotten" / "manual without owner") ----
    if (new.mode == Mode.MANUAL) != (new.manual is not None):
        raise InvariantViolation("MANUAL_MODE_INCONSISTENT")
    if new.mode == Mode.EMERGENCY and not new.emergencies:
        raise InvariantViolation("EMERGENCY_MODE_WITHOUT_EMERGENCY")
    if new.mode in (Mode.AUTOMATIC, Mode.MANUAL) and new.emergencies:
        raise InvariantViolation("EMERGENCY_NOT_SERVED")       # outside safe modes it must be served
    if new.emergencies is not prev.emergencies or new.queues is not prev.queues:
        ids = [e.vehicle_id for e in new.emergencies]
        queued = {v.vehicle_id for q in new.queues.values() for v in q}
        if len(ids) != len(set(ids)) or queued.intersection(ids):
            raise InvariantViolation("EMERGENCY_FIFO_CORRUPT")
        if any(cfg.group_of(e.direction) != e.group for e in new.emergencies):
            raise InvariantViolation("EMERGENCY_GROUP_MISMATCH")

    # ---- I6: queues are consistent (sizes can never be negative: they are lists) ----------------
    # Only re-checked when the queues object changed (cheap: identity check first).
    if new.queues is not prev.queues:
        seen: set[str] = set()
        for direction, queue in new.queues.items():
            if direction not in cfg.directions:
                raise InvariantViolation(f"QUEUE_FOR_UNKNOWN_DIRECTION {direction}")
            for v in queue:
                if v.direction != direction or v.vehicle_id in seen:
                    raise InvariantViolation(f"QUEUE_CORRUPT vehicle {v.vehicle_id}")
                seen.add(v.vehicle_id)
