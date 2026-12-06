import pytest

from app.domain.enums import Direction as D, Mode, Signal, Stage
from app.domain.errors import InvalidInput
from app.domain.models import JunctionConfig, check_clearance_policy, initial_state, signals_for

NS_EW = {"NS": (D.NORTH, D.SOUTH), "EW": (D.EAST, D.WEST)}


def test_signals_only_one_group_can_be_lit():
    cfg = JunctionConfig(phase_groups=NS_EW)
    s = signals_for(cfg, Stage.GREEN, "NS")
    assert s == {D.NORTH: Signal.GREEN, D.SOUTH: Signal.GREEN, D.EAST: Signal.RED, D.WEST: Signal.RED}
    assert set(signals_for(cfg, Stage.ALL_RED, None).values()) == {Signal.RED}
    assert set(signals_for(cfg, None, None).values()) == {None}          # UNKNOWN


@pytest.mark.parametrize("groups", [
    {"NS": (D.NORTH, D.SOUTH)},                                          # only one group
    {"NS": (D.NORTH, D.SOUTH), "X": (D.NORTH, D.EAST)},                  # NORTH in two groups
    {"NS": (D.NORTH,), "EW": ()},                                        # empty group
    {"NS": (D.NORTH, D.NORTH), "EW": (D.EAST,)},                         # duplicate inside one group
    {"NS": ("NORHT",), "EW": ("EAST",)},                                 # typo / unknown direction
])
def test_invalid_config_rejected(groups):
    with pytest.raises(InvalidInput):
        JunctionConfig(phase_groups=groups)


def test_initial_state_is_unknown_and_safe():
    st = initial_state("A", "Junction A", JunctionConfig(phase_groups=NS_EW))
    assert st.mode == Mode.DEGRADED and st.degraded_reason == "STARTUP_SYNC"
    assert st.actual_stage is None                                       # we do not trust the lamps yet
    assert Signal.GREEN not in st.desired_signals.values()
    assert st.target_group == "EW"                                       # first group, sorted


def test_config_normalises_strings_to_enums():
    cfg = JunctionConfig(phase_groups={"NS": ["NORTH", "SOUTH"], "EW": ["EAST", "WEST"]})   # as from JSON
    assert cfg.phase_groups["NS"] == (D.NORTH, D.SOUTH)
    assert all(isinstance(d, D) for d in cfg.directions)


@pytest.mark.parametrize("bad", [{"yellow_s": 0}, {"all_red_s": -1}, {"seq_memory_s": 0},
                                 {"min_green_s": 30, "max_green_s": 20}])
def test_invalid_timings_rejected(bad):
    with pytest.raises(InvalidInput):
        JunctionConfig(phase_groups=NS_EW, **bad)


@pytest.mark.parametrize("groups", [
    {"X": ["NORTH", "EAST"], "Y": ["SOUTH", "WEST"]},          # crossing pairs
    {"NS": ["NORTH", "SOUTH", "WEST"], "E": ["EAST"]},          # a 3rd direction from the other axis
])
def test_group_mixing_axes_rejected(groups):
    """Brief invariant 1: NORTH+SOUTH and EAST+WEST must never be green together."""
    with pytest.raises(InvalidInput, match="mixes NORTH/SOUTH with EAST/WEST"):
        JunctionConfig(phase_groups=groups)


@pytest.mark.parametrize("groups", [
    {"MAIN": ["NORTH", "SOUTH"], "SIDE": ["EAST"]},              # T-junction
    {"N": ["NORTH"], "S": ["SOUTH"], "EW": ["EAST", "WEST"]},    # 3 phases
])
def test_single_axis_groups_allowed(groups):
    JunctionConfig(phase_groups=groups)


@pytest.mark.parametrize("over, field", [({"yellow_s": 4.9}, "yellow_s"), ({"all_red_s": 1.9}, "all_red_s")])
def test_clearance_shorter_than_brief_rejected(over, field):
    """Brief invariant 2: YELLOW 5s, ALL_RED 2s. Longer is fine, shorter never."""
    with pytest.raises(InvalidInput, match=field):
        check_clearance_policy(JunctionConfig(phase_groups=NS_EW, **over))


def test_clearance_at_or_above_minimum_allowed():
    check_clearance_policy(JunctionConfig(phase_groups=NS_EW))                          # defaults 5 / 2
    check_clearance_policy(JunctionConfig(phase_groups=NS_EW, yellow_s=6, all_red_s=3))
