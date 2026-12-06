"""Plan tests 5 and 14: NACK / timeout -> DEGRADED, OFFLINE -> FAIL_SAFE, RESET, recovery."""
from dataclasses import replace

import pytest

from app.domain.engine import decide, fail_safe_decision, start_transition
from app.domain.enums import ControllerStatus, Mode, Signal, Stage, TimerKind
from app.domain.errors import InvalidInput
from app.domain.messages import (ControllerAck, ControllerNack, ControllerOffline, Recover, Reset, Tick,
                                 TimerFired)
from app.domain.models import initial_state

from .helpers import CFG, at, boot_to_green, events, fire, sends, step


def _yellow_pending():
    return start_transition(boot_to_green(), "NS", at(20), reason="test").state


def test_ack_timeout_degrades_makes_lamps_unknown_and_sends_all_red():
    st = _yellow_pending()
    d = step(st, TimerFired(TimerKind.ACK_TIMEOUT, st.transition_id, st.pending.command_id), at(23))
    assert d.state.mode == Mode.DEGRADED and d.state.degraded_reason == "ACK_TIMEOUT"
    assert d.state.actual_stage is None                              # we really do not know
    assert sends(d)[0].stage == Stage.ALL_RED
    assert Signal.GREEN not in d.state.desired_signals.values()


def test_ack_timeout_after_ack_is_stale():
    st = _yellow_pending()
    cid = st.pending.command_id
    acked = step(st, ControllerAck(), at(20.2)).state
    assert step(acked, TimerFired(TimerKind.ACK_TIMEOUT, 0, cid), at(23)).state is acked


def test_nack_degrades_but_lamps_stay_known():
    st = _yellow_pending()
    d = step(st, ControllerNack(reason="busy"), at(20.1))
    assert d.state.mode == Mode.DEGRADED and d.state.controller_status == ControllerStatus.WAITING_ACK
    assert d.state.actual_stage == Stage.GREEN                       # refused -> nothing changed
    assert sends(d)[0].stage == Stage.ALL_RED


def test_nacked_all_red_is_not_resent_no_endless_loop():
    st = step(_yellow_pending(), ControllerNack(), at(20.1)).state  # now pending = ALL_RED
    d = step(st, ControllerNack(), at(20.2))
    assert sends(d) == [] and d.state.pending is None and d.state.mode == Mode.DEGRADED


def test_degraded_by_controller_does_not_auto_resume():
    st = step(_yellow_pending(), ControllerNack(), at(20.1)).state
    st = step(st, ControllerAck(), at(20.3)).state                   # ALL_RED confirmed
    d = fire(st, TimerKind.ALL_RED_DONE, at(22.3))
    assert d.state is st                                             # waits for operator RESET


def test_offline_is_fail_safe_and_needs_reset_plus_ack():
    st = boot_to_green()
    d = step(st, ControllerOffline(), at(30))
    assert d.state.mode == Mode.FAIL_SAFE and sends(d) == []         # can't talk to it
    assert d.state.actual_stage is None and d.state.desired_stage == Stage.ALL_RED

    assert step(d.state, ControllerAck(), at(31)).state is d.state   # ACK alone does nothing

    d = step(d.state, Reset(operator_id="op-7"), at(40))
    assert d.state.mode == Mode.DEGRADED and d.state.degraded_reason == "OPERATOR_RESET"
    assert d.audit[0].actor == "op-7" and sends(d)[0].stage == Stage.ALL_RED

    st = step(d.state, ControllerAck(), at(40.2)).state              # controller proves it is back
    assert fire(st, TimerKind.ALL_RED_DONE, at(42.2)).state is st      # 2s is not enough after a fault (C27)
    d = fire(st, TimerKind.ALL_RED_DONE, at(47.2))                     # full clearance: yellow_s + all_red_s
    assert d.state.mode == Mode.AUTOMATIC and sends(d)[0].stage == Stage.GREEN


def test_reset_outside_safe_mode_is_noop():
    st = boot_to_green()
    d = step(st, Reset(operator_id="op-7"), at(30))
    assert d.state is st and d.result["status"] == "noop"


def test_recovery_mid_yellow_degrades_and_resyncs():                  # plan test 14
    st = step(_yellow_pending(), ControllerAck(), at(20.2)).state    # confirmed YELLOW
    d = step(st, Recover(), at(21))
    assert d.state.mode == Mode.DEGRADED and d.state.degraded_reason == "RECOVERY_AFTER_CRASH"
    assert d.state.actual_stage is None and sends(d)[0].stage == Stage.ALL_RED
    assert events(d)[0] == "RECOVERY_STARTED"


def test_recovery_never_clears_a_fault():
    st = step(boot_to_green(), ControllerOffline(), at(30)).state
    d = step(st, Recover(), at(31))
    assert d.state.mode == Mode.FAIL_SAFE                            # restart != operator RESET


def test_fail_safe_decision_after_invariant_violation():
    st = boot_to_green()
    d = fail_safe_decision(st, "CONFLICTING_GREENS", at(30))
    assert d.state.mode == Mode.FAIL_SAFE and events(d)[0] == "INVARIANT_VIOLATION"
    assert sends(d)[0].stage == Stage.ALL_RED


def test_entering_safe_mode_cancels_manual_override():
    from app.domain.models import ManualOverride
    from app.domain.enums import Direction as D
    st = replace(boot_to_green(), mode=Mode.MANUAL,
                 manual=ManualOverride("EW", D.EAST, "op-1", at(100)))
    d = step(st, ControllerOffline(), at(30))
    assert d.state.manual is None and "MANUAL_CANCELLED" in events(d)


def test_repeated_offline_is_idempotent():
    st = step(boot_to_green(), ControllerOffline(), at(30)).state
    d = step(st, ControllerOffline(), at(31))
    assert d.state is st and d.audit == ()                           # no DB write, no audit spam


# ---------------------------------------------------------------- tick watchdog (lost timers) -------
def _yellow_sent(t=10.0):
    """Stable EW green at 2.4 -> transition to NS at t: YELLOW command pending."""
    return start_transition(boot_to_green(), "NS", at(t), reason="test").state


def test_watchdog_lost_ack_timeout_degrades_but_never_early():
    st = _yellow_sent()                                         # deadline = 10 + 3s
    assert step(st, Tick(), at(13.9)).state is st               # inside grace: the real timer wins
    d = step(st, Tick(), at(14.0))
    assert events(d)[:2] == ["WATCHDOG_FIRED", "CONTROLLER_TIMEOUT"]
    assert d.state.mode == Mode.DEGRADED and d.state.degraded_reason == "ACK_TIMEOUT"


def test_watchdog_lost_yellow_timer_continues_cycle_without_shortening():
    st = step(_yellow_sent(), ControllerAck(), at(10.1)).state  # YELLOW confirmed at 10.1
    assert step(st, Tick(), at(16.0)).state is st               # 5.9s: yellow_s + grace not yet passed
    d = step(st, Tick(), at(16.1))
    assert events(d)[0] == "WATCHDOG_FIRED" and sends(d)[0].stage == Stage.ALL_RED


def test_watchdog_lost_all_red_timer_finishes_recovery():
    st = initial_state("A", "Junction A", CFG)
    st = step(st, Recover("STARTUP_SYNC"), at(0)).state
    st = step(st, ControllerAck(), at(0.1)).state               # ALL_RED confirmed, timer "lost"
    assert step(st, Tick(), at(7.9)).state is st                # hold 7s + grace 1s not yet over
    d = step(st, Tick(), at(8.1))
    assert "RECOVERY_COMPLETED" in events(d) and sends(d)[0].stage == Stage.GREEN


def test_watchdog_never_moves_a_junction_waiting_for_an_operator():
    st = _yellow_sent()
    st = step(st, ControllerNack(), at(10.1)).state             # DEGRADED by the controller
    st = step(st, ControllerAck(), at(10.2)).state if st.pending else st
    for t in (20, 60, 600):
        assert step(st, Tick(), at(t)).state is st


@pytest.mark.parametrize("msg", [ControllerAck("c\x00"), ControllerNack("c" * 200), ControllerNack(None, "r" * 501),
                                 ControllerOffline("bad\x00"), Reset("op\x00"), Reset("o" * 129)])
def test_controller_and_operator_inputs_are_validated(msg):
    with pytest.raises(InvalidInput):
        decide(_yellow_pending(), msg, at(21))
