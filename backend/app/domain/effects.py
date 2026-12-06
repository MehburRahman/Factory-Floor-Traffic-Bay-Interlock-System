"""Outputs of the engine. The engine never DOES anything — it only DESCRIBES what should happen.

Split on purpose (small improvement over the plan, which mixed them in one list):
  * audit   -> written INSIDE the same DB transaction as the new state (atomic with it)
  * effects -> executed AFTER commit (controller command, timers). If we ran them before commit and
               the commit failed, the PLC would act on a state that was never saved.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .enums import Direction, Signal, Stage, TimerKind
from .models import JunctionState


@dataclass(frozen=True, slots=True)
class SendToController:
    command_id: str
    stage: Stage
    group: str | None
    signals: dict[Direction, Signal | None]


@dataclass(frozen=True, slots=True)
class ScheduleTimer:
    kind: TimerKind
    delay_s: float
    transition_id: int
    command_id: str | None = None


Effect = SendToController | ScheduleTimer


@dataclass(frozen=True, slots=True)
class AuditEntry:
    event_type: str
    actor: str = "system"
    direction: Direction | None = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Decision:
    state: JunctionState
    audit: tuple[AuditEntry, ...] = ()
    effects: tuple[Effect, ...] = ()
    result: dict[str, Any] = field(default_factory=dict)   # extra response info, e.g. {"status": "stale_ignored"}
