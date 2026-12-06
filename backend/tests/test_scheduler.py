"""Plan test 11: scoring formula, worked example, min/max green, hysteresis, starvation, ties."""
import pytest

from app.domain import scheduler
from app.domain.enums import Direction as D, Mode, Stage, VehicleType as VT
from app.domain.messages import Tick
from app.domain.models import JunctionConfig

from .helpers import arrive, at, boot_to_green, cycle_to, sends, step


@pytest.fixture
def ns_green():
    """Stable GREEN(NS), confirmed at time g."""
    st, g = cycle_to(boot_to_green(), "NS", 3.0)
    return st, g


def test_worked_example_from_readme(ns_green):
    st, g = ns_green
    st = arrive(st, "TR-1", D.EAST, at(g + 1), vtype=VT.TRUCK)           # waits 30s at g+31
    st = arrive(st, "FL-1", D.NORTH, at(g + 21))                          # waits 10s
    st = arrive(st, "FL-2", D.SOUTH, at(g + 21))
    now = at(g + 31)
    assert scheduler.score_group(st, "NS", now).score == pytest.approx(8.0)    # 2 + 4 + 2
    assert scheduler.score_group(st, "EW", now).score == pytest.approx(13.0)   # 1 + 6 + 6
    d = step(st, Tick(), now)
    assert sends(d)[0].stage == Stage.YELLOW and d.state.target_group == "EW"
    started = d.audit[0]
    assert started.event_type == "TRANSITION_STARTED" and started.details["reason"] == "SCORE"
    assert started.details["scores"]["EW"]["score"] == 13.0               # explainable decision


def test_min_green_prevents_early_switch(ns_green):
    st, g = ns_green
    st = arrive(st, "TR-1", D.EAST, at(g), vtype=VT.TRUCK)
    assert step(st, Tick(), at(g + 9)).state is st                        # 9s < min_green 10s
    assert sends(step(st, Tick(), at(g + 10))) != []                      # 10s: allowed


def test_hysteresis_prevents_flapping(ns_green):
    st, g = ns_green
    st = arrive(st, "FL-1", D.NORTH, at(g + 10))                          # NS: 1 + 4 + 0 = 5
    st = arrive(st, "FL-2", D.EAST, at(g + 5))                            # EW: 1 + 4 + 1 = 6
    assert step(st, Tick(), at(g + 10)).state is st                       # 6 > 5 but not > 5 + 2


def test_max_green_forces_switch_even_if_current_scores_higher(ns_green):
    st, g = ns_green
    for i in range(5):
        st = arrive(st, f"TR-{i}", D.NORTH, at(g + 39), vtype=VT.TRUCK)   # big queue on green side
    st = arrive(st, "EV-1", D.WEST, at(g + 39), vtype=VT.EMPLOYEE_VEHICLE)
    d = step(st, Tick(), at(g + 40))
    assert d.state.target_group == "EW" and d.audit[0].details["reason"] == "MAX_GREEN"


def test_starvation_bonus_wins(ns_green):
    st, g = ns_green
    st = arrive(st, "EV-1", D.EAST, at(g), vtype=VT.EMPLOYEE_VEHICLE)
    s = scheduler.score_group(st, "EW", at(g + 91))
    assert s.starving and s.score > 1000


def test_rest_on_green_when_nobody_waits(ns_green):
    st, g = ns_green
    assert step(st, Tick(), at(g + 500)).state is st                      # no switch, no DB write


def test_tick_does_nothing_outside_automatic_or_mid_transition(ns_green):
    from dataclasses import replace
    st, g = ns_green
    st = arrive(st, "TR-1", D.EAST, at(g), vtype=VT.TRUCK)
    from app.domain.models import ManualOverride
    manual = replace(st, mode=Mode.MANUAL, manual=ManualOverride("NS", D.NORTH, "op", at(g + 999)))
    assert step(manual, Tick(), at(g + 60)).state is manual
    moving = step(st, Tick(), at(g + 60)).state                           # transition started
    assert step(moving, Tick(), at(g + 61)).state is moving               # no second transition


THREE_GROUPS = JunctionConfig(phase_groups={"A": (D.NORTH,), "B": (D.EAST,), "C": (D.WEST,)})


def test_tie_on_score_and_wait_goes_alphabetical():
    st = boot_to_green(THREE_GROUPS)                                      # green on "A"
    st = arrive(st, "x", D.EAST, at(5))
    st = arrive(st, "y", D.WEST, at(5))                                   # identical to x
    now = at(20)
    assert scheduler.score_group(st, "B", now).score == scheduler.score_group(st, "C", now).score
    assert scheduler.pick_switch(st, now).group == "B"


def test_tie_on_score_goes_to_longest_waiting():
    st = boot_to_green(THREE_GROUPS)
    st = arrive(st, "truck", D.EAST, at(10), vtype=VT.TRUCK)              # B: 1 + 6 + 0.2*10 = 9
    st = arrive(st, "fork", D.WEST, at(0), vtype=VT.FORKLIFT)             # C: 1 + 4 + 0.2*20 = 9
    now = at(20)
    assert scheduler.score_group(st, "B", now).score == scheduler.score_group(st, "C", now).score == 9
    assert scheduler.pick_switch(st, now).group == "C"                    # waited longer


def test_first_green_after_recovery_goes_to_busiest_group():
    from app.domain.messages import ControllerAck, Recover
    from app.domain.enums import TimerKind
    from .helpers import fire
    st = arrive(boot_to_green(), "TR-1", D.NORTH, at(5), vtype=VT.TRUCK)
    st = step(st, Recover(), at(6)).state
    st = step(st, ControllerAck(), at(6.1)).state
    assert st.target_group is None
    d = fire(st, TimerKind.ALL_RED_DONE, at(13.1))                       # full recovery clearance (C27)
    assert sends(d)[0].group == "NS"                                      # not blindly the first group
