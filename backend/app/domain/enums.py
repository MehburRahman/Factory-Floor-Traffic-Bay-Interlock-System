"""Domain vocabulary. Pure Python — no framework imports anywhere in app/domain.

StrEnum (Python 3.11+) means every value *is* a str: it serialises to JSON as
"NORTH" with no custom encoder, and compares equal to the plain string.
"""
from enum import StrEnum


class Direction(StrEnum):
    NORTH = "NORTH"
    SOUTH = "SOUTH"
    EAST = "EAST"
    WEST = "WEST"


class VehicleType(StrEnum):
    EMERGENCY = "EMERGENCY"
    TRUCK = "TRUCK"
    FORKLIFT = "FORKLIFT"
    EMPLOYEE_VEHICLE = "EMPLOYEE_VEHICLE"


# Used by the scheduler score. EMERGENCY never reaches the scheduler (it preempts),
# but it has a value so max() over a queue never fails.
PRIORITY: dict[VehicleType, int] = {
    VehicleType.EMERGENCY: 100,
    VehicleType.TRUCK: 3,
    VehicleType.FORKLIFT: 2,
    VehicleType.EMPLOYEE_VEHICLE: 1,
}


class Mode(StrEnum):
    AUTOMATIC = "AUTOMATIC"   # scheduler decides
    MANUAL = "MANUAL"         # operator holds a group green
    EMERGENCY = "EMERGENCY"   # emergency vehicle preemption
    DEGRADED = "DEGRADED"     # controller misbehaved (NACK / timeout / restart) -> all red
    FAIL_SAFE = "FAIL_SAFE"   # controller OFFLINE or invariant violated -> all red, needs RESET


SAFE_MODES = frozenset({Mode.DEGRADED, Mode.FAIL_SAFE})

# DEGRADED caused by OUR side (boot / restart / operator reset) resumes by itself once the
# controller confirms ALL_RED. DEGRADED caused by the CONTROLLER (NACK / timeout) needs RESET.
AUTO_RESUME_REASONS = frozenset({"STARTUP_SYNC", "RECOVERY_AFTER_CRASH", "OPERATOR_RESET"})


class Stage(StrEnum):
    """Stage of the phase cycle. GREEN/YELLOW always belong to exactly one group."""
    GREEN = "GREEN"
    YELLOW = "YELLOW"
    ALL_RED = "ALL_RED"


class Signal(StrEnum):
    GREEN = "GREEN"
    YELLOW = "YELLOW"
    RED = "RED"


class ControllerStatus(StrEnum):
    ONLINE = "ONLINE"            # last command confirmed
    WAITING_ACK = "WAITING_ACK"  # a command is in flight
    NACKED = "NACKED"
    TIMED_OUT = "TIMED_OUT"
    OFFLINE = "OFFLINE"


class TimerKind(StrEnum):
    YELLOW_DONE = "YELLOW_DONE"
    ALL_RED_DONE = "ALL_RED_DONE"
    ACK_TIMEOUT = "ACK_TIMEOUT"


class TelemetryType(StrEnum):
    VEHICLE_ARRIVED = "VEHICLE_ARRIVED"
    VEHICLE_CLEARED = "VEHICLE_CLEARED"
