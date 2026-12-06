"""Domain state. Every class is a FROZEN dataclass.

Why frozen (immutable)?
  * decide(prev, msg, now) builds a NEW state with dataclasses.replace(). `prev` can never be
    mutated by accident, so assert_safe(prev, new) always compares real before/after values.
  * "Did anything change?" becomes a cheap identity check (`new is prev`). The actor uses it to
    skip the database entirely for no-op messages (most 1-second Ticks).
Dict fields are never mutated in place either — handlers always build a new dict.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .enums import SAFE_MODES, ControllerStatus, Direction, Mode, Signal, Stage, VehicleType
from .errors import InvalidInput

# Brief §2.1: NORTH+SOUTH and EAST+WEST must never be GREEN at the same time. A phase group may
# therefore only hold directions of ONE axis; mixing them would make crossing traffic green together.
AXIS: dict[Direction, str] = {Direction.NORTH: "NORTH/SOUTH", Direction.SOUTH: "NORTH/SOUTH",
                              Direction.EAST: "EAST/WEST", Direction.WEST: "EAST/WEST"}

# Brief §2.2: GREEN -> YELLOW (5s) -> ALL_RED (2s). Longer clearance is allowed (only safer); shorter never.
MIN_YELLOW_S = 5.0
MIN_ALL_RED_S = 2.0


@dataclass(frozen=True, slots=True)
class JunctionConfig:
    """Per-junction configuration. Nothing about 'Junction A' or NS/EW is hard-coded:
    any set of disjoint phase groups works (e.g. a T-junction with 3 approaches)."""

    phase_groups: dict[str, tuple[Direction, ...]]
    yellow_s: float = 5.0
    all_red_s: float = 2.0
    min_green_s: float = 10.0
    max_green_s: float = 40.0
    ack_timeout_s: float = 3.0
    starvation_s: float = 90.0
    manual_max_s: float = 300.0
    emergency_max_s: float = 120.0   # plan correction: an emergency hold cannot last forever
    seq_memory_s: float = 300.0      # how long last_seq is kept for vehicles that left (C8)

    def __post_init__(self) -> None:
        if len(self.phase_groups) < 2:
            raise InvalidInput("INVALID_CONFIG", "At least two phase groups are required.")
        normalized: dict[str, tuple[Direction, ...]] = {}
        seen: set[Direction] = set()
        for name, raw_dirs in self.phase_groups.items():
            if not name or not raw_dirs:
                raise InvalidInput("INVALID_CONFIG", f"Phase group '{name}' must have a name and directions.")
            try:
                # Normalise "NORTH" -> Direction.NORTH, and reject typos like "NORHT".
                dirs = tuple(Direction(d) for d in raw_dirs)
            except ValueError as e:
                raise InvalidInput("INVALID_CONFIG", f"Phase group '{name}': {e}") from None
            if len(set(dirs)) != len(dirs):
                raise InvalidInput("INVALID_CONFIG", f"Phase group '{name}' lists a direction twice.")
            overlap = seen.intersection(dirs)
            if overlap:
                # A direction in two groups would make "one active group" no longer mean "no conflict".
                raise InvalidInput("INVALID_CONFIG", f"Direction(s) {sorted(overlap)} appear in more than one group.")
            axes = {AXIS[d] for d in dirs}
            if len(axes) > 1:
                raise InvalidInput("INVALID_CONFIG",
                                   f"Phase group '{name}' mixes NORTH/SOUTH with EAST/WEST directions: crossing "
                                   "traffic would be green together (safety invariant 1).")
            seen.update(dirs)
            normalized[name] = dirs
        # Frozen dataclass: the one legal way to set a field during construction.
        object.__setattr__(self, "phase_groups", normalized)
        for field_name in ("yellow_s", "all_red_s", "min_green_s", "ack_timeout_s",
                           "starvation_s", "manual_max_s", "emergency_max_s", "seq_memory_s"):
            if getattr(self, field_name) <= 0:
                raise InvalidInput("INVALID_CONFIG", f"{field_name} must be > 0.")
        if self.max_green_s < self.min_green_s:
            raise InvalidInput("INVALID_CONFIG", "max_green_s must be >= min_green_s.")

    @property
    def directions(self) -> tuple[Direction, ...]:
        return tuple(d for dirs in self.phase_groups.values() for d in dirs)

    @property
    def group_names(self) -> tuple[str, ...]:
        return tuple(sorted(self.phase_groups))   # sorted -> deterministic tie-breaks

    def group_of(self, direction: Direction) -> str | None:
        for name, dirs in self.phase_groups.items():
            if direction in dirs:
                return name
        return None


def signals_for(config: JunctionConfig, stage: Stage | None, group: str | None) -> dict[Direction, Signal | None]:
    """THE safety-by-construction function.

    Signals are never stored or accepted from outside — they are computed from ONE (stage, group)
    pair. Only `group` can be lit; everything else is RED. Two green groups are therefore not even
    representable. `stage is None` means UNKNOWN (we have no confirmation from the controller).
    """
    if stage is None:
        return {d: None for d in config.directions}
    lit = {Stage.GREEN: Signal.GREEN, Stage.YELLOW: Signal.YELLOW}.get(stage)
    lit_dirs = config.phase_groups.get(group, ()) if lit else ()
    return {d: (lit if d in lit_dirs else Signal.RED) for d in config.directions}


@dataclass(frozen=True, slots=True)
class Vehicle:
    vehicle_id: str
    vehicle_type: VehicleType
    direction: Direction
    arrived_at: datetime   # server receive time (sensor clocks may drift) — assumption A10


@dataclass(frozen=True, slots=True)
class SeqMark:
    """Highest sequence_no seen for a vehicle, and when — so old entries can be pruned (C8)."""
    seq: int
    seen_at: datetime


@dataclass(frozen=True, slots=True)
class PendingCommand:
    """A command sent to the controller that is not yet confirmed. It IS the desired state."""
    command_id: str
    stage: Stage
    group: str | None
    sent_at: datetime
    deadline: datetime


@dataclass(frozen=True, slots=True)
class ManualOverride:
    group: str
    direction: Direction
    operator_id: str
    expires_at: datetime
    request_id: str | None = None


@dataclass(frozen=True, slots=True)
class EmergencyRequest:
    vehicle_id: str
    direction: Direction
    group: str
    requested_at: datetime
    served_from: datetime | None = None   # when it became the ACTIVE emergency (None = waiting/paused);
                                          # the emergency_max_s cap counts from here, not from arrival


@dataclass(frozen=True, slots=True)
class JunctionState:
    junction_id: str
    name: str
    config: JunctionConfig
    mode: Mode

    # --- desired = what we commanded; actual = what the controller CONFIRMED (plan correction C1)
    desired_stage: Stage
    desired_group: str | None
    actual_stage: Stage | None          # None = UNKNOWN (boot, restart, after ack timeout)
    actual_group: str | None

    target_group: str | None            # next group to turn green after ALL_RED
    stage_started_at: datetime | None   # when actual_stage was confirmed (drives timers / min green)
    transition_id: int                  # bumps on every confirmed stage change -> stale timer guard
    controller_status: ControllerStatus
    pending: PendingCommand | None
    command_seq: int                    # deterministic command ids: "<junction>-c<n>"

    queues: dict[Direction, tuple[Vehicle, ...]]
    last_seq: dict[str, SeqMark]
    manual: ManualOverride | None
    emergencies: tuple[EmergencyRequest, ...]   # FIFO; [0] is the one being served
    degraded_reason: str | None

    # ---- derived views (never stored) ----
    @property
    def desired_signals(self) -> dict[Direction, Signal | None]:
        return signals_for(self.config, self.desired_stage, self.desired_group)

    @property
    def actual_signals(self) -> dict[Direction, Signal | None]:
        return signals_for(self.config, self.actual_stage, self.actual_group)

    @property
    def all_red_hold_s(self) -> float:
        """How long ALL_RED must be CONFIRMED before any green (C27).
        Normal cycle: all_red_s — a full, confirmed yellow came first.
        Leaving DEGRADED/FAIL_SAFE: the yellow may have been cut short (entering a safe mode goes to red
        at once) or the lamps were unknown (maybe green until this all-red), so the FULL clearance is
        owed: yellow_s + all_red_s. Found by the crash-during-YELLOW demo: EW got green 3.9s after NS
        yellow began instead of >= 7s."""
        c = self.config
        return c.all_red_s + (c.yellow_s if self.mode in SAFE_MODES else 0.0)

    @property
    def active_emergency(self) -> EmergencyRequest | None:
        return self.emergencies[0] if self.emergencies else None

    @property
    def is_stable_green(self) -> bool:
        """Confirmed GREEN, nothing in flight, desired == actual. Only here may a transition start."""
        # `==` not `is`: safe even if a raw "GREEN" string ever slips in from JSON.
        return (self.pending is None
                and self.actual_stage == Stage.GREEN
                and self.desired_stage == Stage.GREEN
                and self.desired_group == self.actual_group)

    def queue_sizes(self) -> dict[Direction, int]:
        return {d: len(self.queues.get(d, ())) for d in self.config.directions}


def check_clearance_policy(config: JunctionConfig, min_yellow_s: float = MIN_YELLOW_S,
                           min_all_red_s: float = MIN_ALL_RED_S) -> None:
    """Brief §2.2: the clearance may be longer than YELLOW 5s / ALL_RED 2s, never shorter.
    Checked when a junction is created (Runtime). The floor is a parameter only so the real-time
    integration tests can run with 0.2s timings; production always uses the defaults."""
    if config.yellow_s < min_yellow_s:
        raise InvalidInput("INVALID_CONFIG", f"yellow_s must be >= {min_yellow_s:g}s (mandatory clearance).")
    if config.all_red_s < min_all_red_s:
        raise InvalidInput("INVALID_CONFIG", f"all_red_s must be >= {min_all_red_s:g}s (mandatory clearance).")


def initial_state(junction_id: str, name: str, config: JunctionConfig) -> JunctionState:
    """A brand-new junction knows NOTHING about the lamps (actual = UNKNOWN).

    It starts in DEGRADED/STARTUP_SYNC with desired = ALL_RED. The first Recover message makes the
    engine send ALL_RED; after the ACK + all_red_s it goes GREEN on the first group — exactly the
    same path as crash recovery (assumption A9), so there is only one start-up code path to trust.
    """
    return JunctionState(
        junction_id=junction_id,
        name=name,
        config=config,
        mode=Mode.DEGRADED,
        desired_stage=Stage.ALL_RED,
        desired_group=None,
        actual_stage=None,
        actual_group=None,
        target_group=config.group_names[0],
        stage_started_at=None,
        transition_id=0,
        controller_status=ControllerStatus.ONLINE,
        pending=None,
        command_seq=0,
        queues={d: () for d in config.directions},
        last_seq={},
        manual=None,
        emergencies=(),
        degraded_reason="STARTUP_SYNC",
    )
