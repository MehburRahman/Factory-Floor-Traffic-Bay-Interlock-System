"""Plan tests 8, 9, 10: emergency preemption and manual override policies."""

import pytest

from app.domain.engine import start_transition
from app.domain.enums import Direction as D, Mode, Stage, TimerKind, VehicleType as VT
from app.domain.errors import CommandRejected, InvalidInput
from app.domain.messages import (ControllerAck, ControllerOffline, ManualGreenRequest, Reset,
                                 ReturnToAutomatic, Tick)

from .helpers import arrive, at, boot_to_green, complete, events, fire, sends, step, telemetry


def emergency(vid, direction, t, st):
    return step(st, telemetry(vid, direction, 1, vtype=VT.EMERGENCY), at(t))


def emergency_gone(vid, direction, t, st):
    return step(st, telemetry(vid, direction, 2, cleared=True, vtype=VT.EMERGENCY), at(t))


def manual(direction, op="op-1", duration=None, request_id=None):
    return ManualGreenRequest(direction, op, duration, request_id)


# ------------------------------------------------------------------ emergency ----------------
def test_emergency_preempts_immediately_ignoring_min_green():          # plan test 8a
    st = boot_to_green()                                                  # GREEN(EW) since 2.4
    d = emergency("AMB-1", D.NORTH, 3.0, st)                              # 0.6s of green < min 10s
    assert d.state.mode == Mode.EMERGENCY and "EMERGENCY_PREEMPT" in events(d)
    assert sends(d)[0].stage == Stage.YELLOW and d.state.target_group == "NS"
    assert d.state.queue_sizes()[D.NORTH] == 0                            # not in the normal queue
    assert d.state.emergencies[0].served_from == at(3.0)
    st, _ = complete(d.state, 3.0)                                        # full 5s yellow + 2s all-red
    assert st.actual_group == "NS" and st.is_stable_green


def test_emergency_on_green_group_holds_green():
    st = emergency("AMB-1", D.EAST, 3.0, boot_to_green()).state          # EAST already green
    assert sends(step(st, Tick(), at(3.5))) == []
    for i in range(5):
        st = arrive(st, f"TR-{i}", D.NORTH, at(4), vtype=VT.TRUCK)
    assert step(st, Tick(), at(100)).state is st                          # scheduler suspended


def test_emergency_mid_transition_retargets_without_cutting_clearance():   # plan test 8b
    st = start_transition(boot_to_green(), "NS", at(10), reason="scheduler").state
    st = step(st, ControllerAck(), at(10.1)).state                        # YELLOW(EW) confirmed
    d = emergency("AMB-1", D.EAST, 11, st)                                # wants EW, we are leaving EW
    assert sends(d) == [] and d.state.mode == Mode.EMERGENCY              # never abort a clearance
    st = d.state
    assert fire(st, TimerKind.YELLOW_DONE, at(12)).state is st            # early -> re-armed, not cut
    st = fire(st, TimerKind.YELLOW_DONE, at(15.1)).state
    st = step(st, ControllerAck(), at(15.2)).state
    d = fire(st, TimerKind.ALL_RED_DONE, at(17.2))
    assert sends(d)[0].stage == Stage.GREEN and sends(d)[0].group == "EW"   # retargeted from NS


def test_emergency_while_green_command_in_flight_switches_right_after_ack():
    st = start_transition(boot_to_green(), "NS", at(10), reason="scheduler").state
    st = step(st, ControllerAck(), at(10.1)).state
    st = fire(st, TimerKind.YELLOW_DONE, at(15.1)).state
    st = step(st, ControllerAck(), at(15.2)).state
    st = fire(st, TimerKind.ALL_RED_DONE, at(17.2)).state                 # GREEN(NS) pending
    st = emergency("AMB-1", D.WEST, 17.3, st).state
    d = step(st, ControllerAck(), at(17.4))                               # NS green confirmed ...
    assert d.state.actual_group == "NS"
    assert sends(d)[0].stage == Stage.YELLOW and sends(d)[0].group == "NS"  # ... and left at once


def test_conflicting_emergencies_first_come_first_served():
    st = emergency("AMB-1", D.NORTH, 3, boot_to_green()).state
    d = emergency("FIRE-2", D.EAST, 4, st)
    assert "EMERGENCY_QUEUED" in events(d) and d.audit[0].details["position"] == 2
    st, t = complete(d.state, 3)
    assert st.actual_group == "NS"                                        # first one served
    d = emergency_gone("AMB-1", D.NORTH, t + 3, st)
    assert "EMERGENCY_NEXT" in events(d) and sends(d)[0].stage == Stage.YELLOW
    st, t = complete(d.state, t + 3)
    assert st.actual_group == "EW" and st.mode == Mode.EMERGENCY
    d = emergency_gone("FIRE-2", D.EAST, t + 3, st)
    assert d.state.mode == Mode.AUTOMATIC and d.state.emergencies == ()


def test_emergency_cancels_manual_and_returns_to_automatic():          # plan test 9
    st = step(boot_to_green(), manual(D.EAST), at(3)).state              # hold EW manually
    assert st.mode == Mode.MANUAL
    d = emergency("AMB-1", D.NORTH, 4, st)
    assert "MANUAL_CANCELLED_BY_EMERGENCY" in events(d) and d.state.manual is None
    st, t = complete(d.state, 4)
    st = emergency_gone("AMB-1", D.NORTH, t + 2, st).state
    assert st.mode == Mode.AUTOMATIC                                      # not back to MANUAL


def test_emergency_blocked_in_safe_mode_then_served_after_recovery():
    st = step(boot_to_green(), ControllerOffline(), at(3)).state
    d = emergency("AMB-1", D.NORTH, 4, st)
    assert events(d) == ["EMERGENCY_BLOCKED_SAFE_MODE"] and sends(d) == []
    assert d.state.mode == Mode.FAIL_SAFE and len(d.state.emergencies) == 1   # remembered
    st = step(d.state, Reset("op-7"), at(10)).state
    st = step(st, ControllerAck(), at(10.1)).state
    d = fire(st, TimerKind.ALL_RED_DONE, at(17.1))                        # full recovery clearance (C27)
    assert d.state.mode == Mode.EMERGENCY                                 # resumes INTO emergency
    assert sends(d)[0].stage == Stage.GREEN and sends(d)[0].group == "NS"


def test_emergency_hold_times_out_if_cleared_never_arrives():
    st = emergency("AMB-1", D.EAST, 3, boot_to_green()).state            # held from t=3
    assert step(st, Tick(), at(3 + 120)).state is st                      # exactly the limit: hold
    d = step(st, Tick(), at(3 + 121))
    assert "EMERGENCY_TIMEOUT" in events(d) and d.state.mode == Mode.AUTOMATIC


def test_emergency_hold_timer_counts_from_service_not_arrival():
    st = emergency("AMB-1", D.EAST, 3, boot_to_green()).state            # served from 3
    st = emergency("FIRE-2", D.NORTH, 4, st).state                       # waits in the FIFO
    st = emergency_gone("AMB-1", D.EAST, 200, st).state                  # FIRE-2 served from 200
    assert st.emergencies[0].served_from == at(200)
    assert "EMERGENCY_TIMEOUT" not in events(step(st, Tick(), at(250)))   # 50s, not 246s


def test_duplicate_emergency_arrival_and_unknown_clear():
    st = emergency("AMB-1", D.NORTH, 3, boot_to_green()).state
    d = step(st, telemetry("AMB-1", D.NORTH, 2, vtype=VT.EMERGENCY), at(4))
    assert events(d) == ["EMERGENCY_ALREADY_KNOWN"] and len(d.state.emergencies) == 1
    d = emergency_gone("AMB-9", D.NORTH, 5, st)
    assert events(d) == ["CLEAR_UNKNOWN_VEHICLE"]


# ------------------------------------------------------------------ manual -------------------
def test_manual_accepted_transitions_and_suspends_scheduler():
    d = step(boot_to_green(), manual(D.NORTH, duration=120), at(3))     # min_green ignored
    assert d.state.mode == Mode.MANUAL and sends(d)[0].stage == Stage.YELLOW
    accepted = next(a for a in d.audit if a.event_type == "MANUAL_ACCEPTED")
    assert accepted.actor == "op-1" and accepted.details["duration_s"] == 120
    st, t = complete(d.state, 3)
    for i in range(5):
        st = arrive(st, f"TR-{i}", D.EAST, at(t), vtype=VT.TRUCK)
    assert step(st, Tick(), at(t + 60)).state is st                       # scheduler suspended


def test_manual_for_current_green_just_holds():
    d = step(boot_to_green(), manual(D.WEST), at(3))                     # EW already green
    assert d.state.mode == Mode.MANUAL and sends(d) == []


def test_manual_during_transition_is_rejected():                         # plan test 10a
    st = start_transition(boot_to_green(), "NS", at(10), reason="scheduler").state
    with pytest.raises(CommandRejected) as e:
        step(st, manual(D.EAST), at(10.5))
    assert e.value.code == "TRANSITION_IN_PROGRESS"


def test_same_group_request_extends_override():
    st = step(boot_to_green(), manual(D.EAST, duration=60), at(3)).state
    d = step(st, manual(D.WEST, op="op-2", duration=100), at(20))       # WEST is in EW too
    assert events(d) == ["MANUAL_EXTENDED"] and sends(d) == []
    assert d.result["status"] == "extended"
    assert d.state.manual.expires_at == at(120) and d.state.manual.operator_id == "op-2"


def test_conflicting_operators_last_wins_and_is_audited():
    st = step(boot_to_green(), manual(D.EAST, op="op-1"), at(3)).state
    d = step(st, manual(D.NORTH, op="op-2"), at(5))
    sup = next(a for a in d.audit if a.event_type == "MANUAL_SUPERSEDED")
    assert sup.details["previous_operator"] == "op-1" and sup.actor == "op-2"
    assert d.state.manual.group == "NS" and d.state.target_group == "NS"


def test_manual_expires_back_to_automatic():                              # plan test 10b
    st = step(boot_to_green(), manual(D.EAST, duration=30), at(3)).state
    assert step(st, Tick(), at(32.9)).state is st
    d = step(st, Tick(), at(33))
    assert "MANUAL_EXPIRED" in events(d) and d.state.mode == Mode.AUTOMATIC


@pytest.mark.parametrize("setup, code", [
    (lambda st: step(st, ControllerOffline(), at(3)).state, "SAFE_MODE_ACTIVE"),
    (lambda st: emergency("AMB-1", D.EAST, 3, st).state, "EMERGENCY_ACTIVE"),
])
def test_manual_rejected_in_emergency_and_safe_modes(setup, code):
    st = setup(boot_to_green())
    with pytest.raises(CommandRejected) as e:
        step(st, manual(D.NORTH), at(4))
    assert e.value.code == code


def test_return_to_automatic():
    st = boot_to_green()
    d = step(st, ReturnToAutomatic("op-1"), at(3))
    assert d.state is st and d.result["status"] == "noop"                 # idempotent
    st = step(st, manual(D.EAST), at(3)).state
    d = step(st, ReturnToAutomatic("op-1"), at(4))
    assert d.state.mode == Mode.AUTOMATIC and "MANUAL_RELEASED" in events(d)


def test_manual_request_id_is_idempotent():
    st = step(boot_to_green(), manual(D.EAST, request_id="r-1"), at(3)).state
    d = step(st, manual(D.EAST, request_id="r-1"), at(4))
    assert d.state is st and d.result["status"] == "duplicate"


@pytest.mark.parametrize("req, code", [
    (manual(D.EAST, duration=0), "INVALID_DURATION"),
    (manual(D.EAST, duration=301), "INVALID_DURATION"),                  # rejected, not capped
    (manual(D.EAST, op=""), "INVALID_COMMAND"),
])
def test_manual_invalid_requests(req, code):
    with pytest.raises(InvalidInput) as e:
        step(boot_to_green(), req, at(3))
    assert e.value.code == code


def test_emergency_retarget_is_visible_immediately_and_audited():
    st = step(cycle_to_ns(), manual(D.WEST), at(30)).state             # NS green -> clearing to EW
    d = emergency("AMB-1", D.NORTH, 30.5, st)                            # ambulance wants NS back
    assert d.state.target_group == "NS"                                  # state tells the truth now
    rt = next(a for a in d.audit if a.event_type == "EMERGENCY_RETARGET")
    assert rt.details == {"from": "EW", "to": "NS", "vehicle_id": "AMB-1"}
    assert sends(d) == []                                                # clearance is not touched


def test_emergency_rerouted_to_other_approach():
    st = emergency("AMB-1", D.NORTH, 3, boot_to_green()).state
    d = step(st, telemetry("AMB-1", D.EAST, 2, vtype=VT.EMERGENCY), at(4))
    assert "EMERGENCY_REROUTED" in events(d) and d.state.emergencies[0].group == "EW"
    assert len(d.state.emergencies) == 1


def test_request_id_reused_for_different_request_is_rejected():
    st = step(boot_to_green(), manual(D.EAST, request_id="r-1"), at(3)).state
    with pytest.raises(CommandRejected) as e:
        step(st, manual(D.NORTH, op="op-2", request_id="r-1"), at(4))
    assert e.value.code == "IDEMPOTENCY_KEY_REUSED"


@pytest.mark.parametrize("msg", [ReturnToAutomatic(""), Reset("")])
def test_operator_id_required_for_every_operator_command(msg):
    with pytest.raises(InvalidInput):
        step(boot_to_green(), msg, at(3))


def cycle_to_ns():
    from .helpers import cycle_to
    return cycle_to(boot_to_green(), "NS", 3)[0]
