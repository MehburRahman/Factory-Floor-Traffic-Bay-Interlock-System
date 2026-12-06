"""Inputs to the engine. Everything that can change a junction arrives as one of these messages —
HTTP commands, telemetry, controller replies, timers, the 1-second tick and boot recovery.
They all go through the same mailbox, which is what makes per-junction serialization possible.

Note: there is no message that carries a signal colour. Operators express INTENT
(MANUAL_GREEN_REQUEST), never state — that is invariant 3 ("no direct state writes").
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from .enums import Direction, TelemetryType, TimerKind, VehicleType


@dataclass(frozen=True, slots=True)
class Telemetry:
    event_id: str
    event_type: TelemetryType
    direction: Direction
    vehicle_id: str
    vehicle_type: VehicleType
    sequence_no: int
    timestamp: datetime          # sensor time — informational; ordering uses sequence_no


@dataclass(frozen=True, slots=True)
class ManualGreenRequest:
    direction: Direction
    operator_id: str
    duration_s: float | None = None
    request_id: str | None = None


@dataclass(frozen=True, slots=True)
class ReturnToAutomatic:
    operator_id: str


@dataclass(frozen=True, slots=True)
class Reset:
    operator_id: str


@dataclass(frozen=True, slots=True)
class ControllerAck:
    command_id: str | None = None    # None = "the currently pending command"


@dataclass(frozen=True, slots=True)
class ControllerNack:
    command_id: str | None = None
    reason: str = ""


@dataclass(frozen=True, slots=True)
class ControllerOffline:
    reason: str = ""


@dataclass(frozen=True, slots=True)
class TimerFired:
    kind: TimerKind
    transition_id: int
    command_id: str | None = None


@dataclass(frozen=True, slots=True)
class Tick:
    pass


@dataclass(frozen=True, slots=True)
class Recover:
    """Sent once per junction at boot (and on creation): re-sync with the controller via ALL_RED."""
    reason: str = "RECOVERY_AFTER_CRASH"


Message = (Telemetry | ManualGreenRequest | ReturnToAutomatic | Reset | ControllerAck
           | ControllerNack | ControllerOffline | TimerFired | Tick | Recover)
