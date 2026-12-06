"""Plan test 2: hand-craft UNSAFE states and prove assert_safe() refuses every one of them."""
from dataclasses import replace

import pytest

from app.domain.enums import Direction as D, Mode, Stage
from app.domain.errors import InvariantViolation
from app.domain.invariants import assert_safe
from app.domain.models import PendingCommand

from .helpers import at, boot_to_green

GREEN_EW = boot_to_green()          # stable GREEN(EW), confirmed at t=2.4


def _bad(new, now=at(30), prev=GREEN_EW):
    with pytest.raises(InvariantViolation) as e:
        assert_safe(prev, new, now)
    return str(e.value)


def test_green_commanded_while_other_group_actually_green():
    # Each side alone looks fine; together this is the crash scenario (plan correction C2).
    assert "GREEN_WITHOUT_CONFIRMED_ALL_RED" in _bad(replace(GREEN_EW, desired_group="NS"))


def test_direct_green_to_green_is_illegal():
    allred = replace(GREEN_EW, actual_stage=Stage.ALL_RED, actual_group=None, stage_started_at=at(0))
    prev = replace(allred, desired_stage=Stage.GREEN, desired_group="EW")
    assert "GREEN must follow ALL_RED" in _bad(replace(allred, desired_group="NS"), prev=prev)


def test_all_red_too_short():
    allred = replace(GREEN_EW, desired_stage=Stage.ALL_RED, desired_group=None,
                     actual_stage=Stage.ALL_RED, actual_group=None, stage_started_at=at(29))
    assert "ALL_RED_TOO_SHORT" in _bad(replace(allred, desired_stage=Stage.GREEN, desired_group="NS"),
                                       prev=allred, now=at(30))     # only 1s of the required 2s


def test_safe_modes_never_command_green():
    assert "DEGRADED_MUST_BE_ALL_RED" in _bad(replace(GREEN_EW, mode=Mode.DEGRADED))


def test_lit_stage_needs_a_real_group():
    assert "INVALID_GROUP" in _bad(replace(GREEN_EW, desired_group=None))


def test_actual_cannot_change_without_ack():
    # Lamps "became" ALL_RED although nothing was pending: violates only the ACK rule.
    assert "ACTUAL_CHANGED_WITHOUT_ACK" in _bad(
        replace(GREEN_EW, actual_stage=Stage.ALL_RED, actual_group=None))


def test_pending_must_match_desired():
    p = PendingCommand("A-c9", Stage.ALL_RED, None, at(30), at(33))
    assert "PENDING_COMMAND_DIFFERS" in _bad(replace(GREEN_EW, pending=p))


def test_yellow_requires_confirmed_green_of_same_group():
    assert "YELLOW_WITHOUT_CONFIRMED_GREEN" in _bad(
        replace(GREEN_EW, desired_stage=Stage.YELLOW, desired_group="NS"))


def test_stable_state_passes():
    assert_safe(GREEN_EW, GREEN_EW, at(30))


def _confirmed_yellow():
    from app.domain.engine import start_transition
    from app.domain.messages import ControllerAck
    from .helpers import step
    return step(start_transition(GREEN_EW, "NS", at(20), reason="t").state, ControllerAck(), at(20.2)).state


def test_yellow_too_short_is_caught():
    y = _confirmed_yellow()                                          # YELLOW confirmed at 20.2
    early = replace(y, desired_stage=Stage.ALL_RED, desired_group=None)
    assert "YELLOW_TOO_SHORT" in _bad(early, prev=y, now=at(21.0))   # only 0.8s of 5s


def test_all_red_must_follow_yellow_in_normal_operation():
    # GREEN -> ALL_RED skipping yellow is only legal when entering a safe mode.
    skip = replace(GREEN_EW, desired_stage=Stage.ALL_RED, desired_group=None)
    assert "ALL_RED must follow YELLOW" in _bad(skip)
    assert_safe(GREEN_EW, replace(skip, mode=Mode.DEGRADED), at(30))   # fail-safe: allowed


def test_yellow_after_non_green_is_illegal():
    allred = replace(GREEN_EW, desired_stage=Stage.ALL_RED, desired_group=None)
    # actual is still GREEN(EW) so I1b passes; only the transition rule can catch ALL_RED -> YELLOW.
    assert "YELLOW must follow GREEN" in _bad(
        replace(allred, desired_stage=Stage.YELLOW, desired_group="EW"), prev=allred)


def test_queue_duplicate_vehicle_is_caught():
    from app.domain.enums import Direction as D, VehicleType
    from app.domain.models import Vehicle
    v = Vehicle("FL-1", VehicleType.FORKLIFT, D.NORTH, at(1))
    vs = replace(v, direction=D.SOUTH)
    queues = {**GREEN_EW.queues, D.NORTH: (v,), D.SOUTH: (vs,)}            # same id on two approaches
    assert "QUEUE_CORRUPT" in _bad(replace(GREEN_EW, queues=queues))


def test_queue_vehicle_on_wrong_approach_is_caught():
    from app.domain.enums import Direction as D, VehicleType
    from app.domain.models import Vehicle
    queues = {**GREEN_EW.queues, D.NORTH: (Vehicle("FL-1", VehicleType.FORKLIFT, D.EAST, at(1)),)}
    assert "QUEUE_CORRUPT" in _bad(replace(GREEN_EW, queues=queues))


def test_queue_for_direction_not_in_config_is_caught():
    from app.domain.enums import Direction as D
    from app.domain.models import JunctionConfig
    from .helpers import boot_to_green as boot
    st = boot(JunctionConfig(phase_groups={"NS": (D.NORTH, D.SOUTH), "E": (D.EAST,)}))   # no WEST
    assert "QUEUE_FOR_UNKNOWN_DIRECTION" in _bad(replace(st, queues={**st.queues, D.WEST: ()}), prev=st)


def test_mode_and_data_must_agree():
    from app.domain.enums import Direction as D
    from app.domain.models import EmergencyRequest
    assert "MANUAL_MODE_INCONSISTENT" in _bad(replace(GREEN_EW, mode=Mode.MANUAL))
    assert "EMERGENCY_MODE_WITHOUT_EMERGENCY" in _bad(replace(GREEN_EW, mode=Mode.EMERGENCY))
    forgotten = (EmergencyRequest("AMB-1", D.NORTH, "NS", at(1)),)
    assert "EMERGENCY_NOT_SERVED" in _bad(replace(GREEN_EW, emergencies=forgotten))
    wrong_group = (EmergencyRequest("AMB-1", D.NORTH, "EW", at(1)),)
    assert "EMERGENCY_GROUP_MISMATCH" in _bad(replace(GREEN_EW, mode=Mode.EMERGENCY, emergencies=wrong_group))


def test_safe_mode_can_only_be_left_through_recovery():
    allred = replace(GREEN_EW, desired_stage=Stage.ALL_RED, desired_group=None,
                     actual_stage=Stage.ALL_RED, actual_group=None, stage_started_at=at(10))
    fail_safe = replace(allred, mode=Mode.FAIL_SAFE, degraded_reason="CONTROLLER_OFFLINE")
    assert "ILLEGAL_SAFE_MODE_EXIT" in _bad(replace(fail_safe, mode=Mode.AUTOMATIC, degraded_reason=None),
                                            prev=fail_safe, now=at(30))      # no RESET
    nacked = replace(allred, mode=Mode.DEGRADED, degraded_reason="CONTROLLER_NACK")
    assert "ILLEGAL_SAFE_MODE_EXIT" in _bad(replace(nacked, mode=Mode.AUTOMATIC, degraded_reason=None),
                                            prev=nacked, now=at(30))         # needs RESET
    syncing = replace(allred, mode=Mode.DEGRADED, degraded_reason="STARTUP_SYNC")
    assert "ILLEGAL_SAFE_MODE_EXIT" in _bad(replace(syncing, mode=Mode.AUTOMATIC, degraded_reason=None),
                                            prev=syncing, now=at(11))        # all-red only 1s
    assert "ILLEGAL_SAFE_MODE_EXIT" in _bad(replace(syncing, mode=Mode.AUTOMATIC, degraded_reason=None),
                                            prev=syncing, now=at(16.9))      # < yellow_s + all_red_s (C27)
    assert_safe(syncing, replace(syncing, mode=Mode.AUTOMATIC, degraded_reason=None), at(17))  # legal


def test_first_green_after_a_safe_mode_needs_the_full_clearance():
    """C27: entering a safe mode may cut the yellow short, so the next green waits yellow_s + all_red_s."""
    syncing = replace(GREEN_EW, mode=Mode.DEGRADED, degraded_reason="OPERATOR_RESET",
                      desired_stage=Stage.ALL_RED, desired_group=None, actual_stage=Stage.ALL_RED,
                      actual_group=None, stage_started_at=at(10))
    green = replace(syncing, mode=Mode.AUTOMATIC, degraded_reason=None, desired_stage=Stage.GREEN,
                    desired_group="NS", stage_started_at=at(10), pending=None)
    assert "ALL_RED_TOO_SHORT" in _bad(green, prev=syncing, now=at(16))
    assert syncing.all_red_hold_s == 7.0 and replace(syncing, mode=Mode.AUTOMATIC).all_red_hold_s == 2.0


def test_emergency_fifo_must_be_unique_and_disjoint_from_queues():
    from app.domain.enums import Direction as D, VehicleType
    from app.domain.models import EmergencyRequest, Vehicle
    amb = EmergencyRequest("AMB-1", D.NORTH, "NS", at(1))
    em = replace(GREEN_EW, mode=Mode.EMERGENCY)
    assert "EMERGENCY_FIFO_CORRUPT" in _bad(replace(em, emergencies=(amb, amb)))           # twice
    queued = {**GREEN_EW.queues, D.NORTH: (Vehicle("AMB-1", VehicleType.EMERGENCY, D.NORTH, at(1)),)}
    assert "EMERGENCY_FIFO_CORRUPT" in _bad(replace(em, emergencies=(amb,), queues=queued))  # also queued


def test_crossing_greens_inside_one_group_caught():
    """I1c, defence in depth: config validation forbids a mixed-axis group, but if one ever got in
    (a bug, a hand-edited DB row) the invariant checker must still refuse NORTH+EAST green."""
    cfg = GREEN_EW.config
    bad_cfg = replace(cfg)
    object.__setattr__(bad_cfg, "phase_groups", {"NS": (D.SOUTH,), "EW": (D.EAST, D.WEST, D.NORTH)})
    assert "CROSSING_GREENS" in _bad(replace(GREEN_EW, config=bad_cfg))
