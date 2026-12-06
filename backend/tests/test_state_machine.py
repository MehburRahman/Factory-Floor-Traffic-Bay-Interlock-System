"""Plan tests 1, 3, 4, 12 + start-up: the light cycle and desired-vs-actual."""
import pytest

from app.domain.engine import start_transition
from app.domain.enums import ControllerStatus, Direction as D, Mode, Signal, Stage, TimerKind
from app.domain.errors import CommandRejected
from app.domain.messages import ControllerAck, TimerFired
from app.domain.models import initial_state

from .helpers import CFG, at, boot_to_green, events, fire, sends, step, timers


def test_startup_goes_all_red_then_green_and_never_trusts_unknown_lamps():
    st = initial_state("A", "Junction A", CFG)
    from app.domain.messages import Recover
    d = step(st, Recover("STARTUP_SYNC"), at(0))
    assert [c.stage for c in sends(d)] == [Stage.ALL_RED]        # first thing ever sent: ALL_RED
    assert d.state.actual_stage is None                          # still unknown until ACK

    d = step(d.state, ControllerAck(), at(0.2))
    assert d.state.actual_stage == Stage.ALL_RED
    # lamps were unknown (maybe green): the full clearance yellow_s + all_red_s is owed (C27)
    assert timers(d, TimerKind.ALL_RED_DONE)[0].delay_s == 7.0
    early = fire(d.state, TimerKind.ALL_RED_DONE, at(2.2))
    assert early.state is d.state and timers(early)[0].delay_s == pytest.approx(5.0)   # re-armed

    d = fire(d.state, TimerKind.ALL_RED_DONE, at(7.2))
    assert d.state.mode == Mode.AUTOMATIC and "RECOVERY_COMPLETED" in events(d)
    assert sends(d)[0].stage == Stage.GREEN and sends(d)[0].group == "EW"

    st = step(d.state, ControllerAck(), at(7.4)).state
    assert st.is_stable_green and st.actual_group == "EW"


def test_normal_cycle_green_yellow_allred_green_with_acks():          # plan test 1
    st = boot_to_green()                                             # GREEN(EW) at t=2.4

    d = start_transition(st, "NS", at(20), reason="test")
    assert sends(d)[0].stage == Stage.YELLOW and sends(d)[0].group == "EW"
    assert d.state.actual_stage == Stage.GREEN                       # not believed until ACK
    assert timers(d, TimerKind.YELLOW_DONE) == []                    # timer starts on ACK, not send

    d = step(d.state, ControllerAck(), at(20.2))
    assert d.state.actual_signals[D.EAST] == Signal.YELLOW
    assert timers(d, TimerKind.YELLOW_DONE)[0].delay_s == 5.0

    d = fire(d.state, TimerKind.YELLOW_DONE, at(25.2))
    assert sends(d)[0].stage == Stage.ALL_RED

    d = step(d.state, ControllerAck(), at(25.4))
    assert set(d.state.actual_signals.values()) == {Signal.RED}
    assert timers(d, TimerKind.ALL_RED_DONE)[0].delay_s == 2.0

    d = fire(d.state, TimerKind.ALL_RED_DONE, at(27.4))
    assert sends(d)[0].stage == Stage.GREEN and sends(d)[0].group == "NS"

    st = step(d.state, ControllerAck(), at(27.6)).state
    assert st.actual_signals == {D.NORTH: Signal.GREEN, D.SOUTH: Signal.GREEN,
                                 D.EAST: Signal.RED, D.WEST: Signal.RED}
    assert st.is_stable_green and st.target_group is None


def test_no_green_to_green_a_new_transition_is_refused_mid_cycle():   # plan test 3
    st = boot_to_green()
    d = start_transition(st, "NS", at(20), reason="test")
    with pytest.raises(CommandRejected) as e:
        start_transition(d.state, "EW", at(20.1), reason="test")
    assert e.value.code == "TRANSITION_IN_PROGRESS"


def test_transition_to_current_group_is_a_noop():
    st = boot_to_green()
    assert start_transition(st, "EW", at(20), reason="test").state is st


def test_actual_changes_only_on_matching_ack():                       # plan test 4
    st = start_transition(boot_to_green(), "NS", at(20), reason="test").state
    d = step(st, ControllerAck(command_id="A-c999"), at(20.1))       # wrong id
    assert d.state is st                                             # nothing changed ...
    assert events(d) == ["STALE_ACK"] and d.result["status"] == "stale_ignored"   # ... but audited
    assert d.state.actual_stage == Stage.GREEN


def test_ack_with_nothing_pending_is_stale():
    st = boot_to_green()
    d = step(st, ControllerAck(), at(30))
    assert d.state is st and events(d) == ["STALE_ACK"]


def test_stale_stage_timer_is_ignored():                              # plan test 12
    st = start_transition(boot_to_green(), "NS", at(20), reason="test").state
    yellow = step(st, ControllerAck(), at(20.2)).state
    old = TimerFired(TimerKind.YELLOW_DONE, yellow.transition_id - 1)
    assert step(yellow, old, at(26)).state is yellow                 # same object -> no DB write


def test_timer_firing_early_is_rearmed_not_shortened():
    st = start_transition(boot_to_green(), "NS", at(20), reason="test").state
    yellow = step(st, ControllerAck(), at(20.2)).state
    d = fire(yellow, TimerKind.YELLOW_DONE, at(25.1))                # 0.1s early
    assert d.state is yellow and sends(d) == []
    assert timers(d, TimerKind.YELLOW_DONE)[0].delay_s == pytest.approx(0.1)


def test_controller_status_tracks_the_command():
    st = boot_to_green()
    assert st.controller_status == ControllerStatus.ONLINE
    d = start_transition(st, "NS", at(20), reason="test")
    assert d.state.controller_status == ControllerStatus.WAITING_ACK
    assert d.state.desired_signals[D.EAST] == Signal.YELLOW          # desired moved ...
    assert d.state.actual_signals[D.EAST] == Signal.GREEN            # ... actual did not


def test_transition_to_unknown_group_is_invalid_input():
    from app.domain.errors import InvalidInput
    with pytest.raises(InvalidInput) as e:
        start_transition(boot_to_green(), "XX", at(20), reason="test")
    assert e.value.code == "UNKNOWN_GROUP"
