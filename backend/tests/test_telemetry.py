"""Plan test 7 + telemetry rules: list queues, ordering per vehicle, never negative."""

import pytest

from app.domain.enums import Direction as D, Mode
from app.domain.errors import InvalidInput
from app.domain.messages import ControllerOffline
from app.domain.models import JunctionConfig

from .helpers import arrive, at, boot_to_green, events, step, telemetry


def test_arrival_queues_vehicle_and_clear_removes_it():
    st = arrive(boot_to_green(), "FL-1", D.EAST, at(10))              # EW is green: crosses legally
    assert [v.vehicle_id for v in st.queues[D.EAST]] == ["FL-1"]
    assert st.queues[D.EAST][0].arrived_at == at(10)                 # server receive time (A10)
    d = step(st, telemetry("FL-1", D.EAST, 2, cleared=True), at(15))
    assert d.state.queues[D.EAST] == () and events(d) == ["VEHICLE_CLEARED"]
    assert d.audit[0].details["waited_s"] == 5.0


def test_clear_of_unknown_vehicle_never_goes_negative():
    st = boot_to_green()
    d = step(st, telemetry("GHOST", D.EAST, 1, cleared=True), at(10))
    assert d.state.queue_sizes()[D.EAST] == 0 and events(d) == ["CLEAR_UNKNOWN_VEHICLE"]


def test_out_of_order_cleared_then_late_arrived_is_not_queued():   # plan test 7
    st = boot_to_green()
    st = step(st, telemetry("FL-9", D.NORTH, 5, cleared=True), at(10)).state   # CLEARED(5) first
    d = step(st, telemetry("FL-9", D.NORTH, 4), at(11))                        # late ARRIVED(4)
    assert d.result["status"] == "stale_ignored" and events(d) == ["TELEMETRY_STALE"]
    assert d.state.queues[D.NORTH] == ()                             # not stuck in the queue forever
    assert d.state.queues is st.queues


def test_replayed_sequence_number_is_stale():
    st = arrive(boot_to_green(), "FL-1", D.NORTH, at(10), seq=7)
    d = step(st, telemetry("FL-1", D.NORTH, 7, event_id="different-id"), at(11))
    assert d.result["status"] == "stale_ignored"


def test_second_arrival_same_direction_does_not_duplicate():
    st = arrive(boot_to_green(), "FL-1", D.NORTH, at(10), seq=1)
    d = step(st, telemetry("FL-1", D.NORTH, 2), at(12))
    assert len(d.state.queues[D.NORTH]) == 1 and events(d) == ["VEHICLE_ALREADY_QUEUED"]
    assert d.state.queues[D.NORTH][0].arrived_at == at(10)           # waiting time not reset


def test_vehicle_reported_on_other_approach_is_moved_not_duplicated():
    st = arrive(boot_to_green(), "FL-1", D.NORTH, at(10), seq=1)
    st = step(st, telemetry("FL-1", D.EAST, 2), at(12)).state
    assert st.queues[D.NORTH] == () and len(st.queues[D.EAST]) == 1


def test_unknown_direction_is_rejected():
    t_junction = JunctionConfig(phase_groups={"NS": (D.NORTH, D.SOUTH), "E": (D.EAST,)})
    st = boot_to_green(t_junction)
    with pytest.raises(InvalidInput) as e:
        step(st, telemetry("FL-1", D.WEST, 1), at(10))
    assert e.value.code == "UNKNOWN_DIRECTION"


def test_last_seq_is_pruned_but_queued_vehicles_are_kept():
    st = arrive(boot_to_green(), "OLD", D.NORTH, at(10), seq=1)
    st = step(st, telemetry("OLD", D.NORTH, 2, cleared=True), at(11)).state
    st = arrive(st, "WAITING", D.SOUTH, at(12))                      # still queued after 1h
    st = arrive(st, "NEW", D.EAST, at(12 + st.config.seq_memory_s))
    assert "OLD" not in st.last_seq                                  # left long ago -> forgotten
    assert {"WAITING", "NEW"} <= st.last_seq.keys()


def test_queues_stay_accurate_in_fail_safe():
    st = step(boot_to_green(), ControllerOffline(), at(5)).state
    st = arrive(st, "FL-1", D.NORTH, at(10))
    assert st.mode == Mode.FAIL_SAFE and st.queue_sizes()[D.NORTH] == 1


@pytest.mark.parametrize("vid, seq", [("", 1), ("FL-1", -1)])
def test_domain_rejects_invalid_telemetry_itself(vid, seq):
    with pytest.raises(InvalidInput) as e:
        step(boot_to_green(), telemetry(vid, D.NORTH, seq), at(5))
    assert e.value.code == "INVALID_TELEMETRY"


def test_crossing_on_red_is_recorded_as_violation():
    st = arrive(boot_to_green(), "FL-1", D.NORTH, at(5))                 # EW green -> NORTH is red
    d = step(st, telemetry("FL-1", D.NORTH, 2, cleared=True), at(6))
    assert d.state.queues[D.NORTH] == ()                                  # reality is accepted ...
    assert events(d) == ["VEHICLE_CLEARED", "RED_LIGHT_VIOLATION"]        # ... and flagged
    assert d.audit[0].details["signal_at_clear"] == "RED"


def test_crossing_on_green_is_not_a_violation():
    st = arrive(boot_to_green(), "FL-1", D.EAST, at(5))
    d = step(st, telemetry("FL-1", D.EAST, 2, cleared=True), at(6))
    assert events(d) == ["VEHICLE_CLEARED"]


@pytest.mark.parametrize("vid", ["", "V\x001", "x" * 129, "line\nbreak"])
def test_unstorable_or_oversized_ids_are_rejected(vid):
    with pytest.raises(InvalidInput) as e:
        step(boot_to_green(), telemetry(vid, D.NORTH, 1, event_id="ok-1"), at(3))
    assert e.value.code == "INVALID_TELEMETRY" and e.value.details == {"field": "vehicle_id"}
