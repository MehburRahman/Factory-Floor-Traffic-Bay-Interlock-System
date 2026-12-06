"""Non-blocking timers. No sleep(), no tasks per timer: `loop.call_later` + a synchronous `tell`.

Timers never touch state. When one fires it only POSTS a TimerFired message into the junction's
mailbox; the engine decides whether it is still valid (transition_id / command_id guards).
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable

from app.domain.effects import ScheduleTimer
from app.domain.enums import TimerKind
from app.domain.messages import Message, TimerFired

Tell = Callable[[str, Message], None]


class TimerService:
    def __init__(self, tell: Tell):
        self._tell = tell
        self._handles: dict[tuple[str, TimerKind], asyncio.TimerHandle] = {}

    def schedule(self, junction_id: str, timer: ScheduleTimer) -> None:
        key = (junction_id, timer.kind)
        old = self._handles.pop(key, None)
        if old is not None:
            old.cancel()        # only the newest timer of each kind matters (the engine would ignore the old one anyway)
        msg = TimerFired(timer.kind, timer.transition_id, timer.command_id)
        self._handles[key] = asyncio.get_running_loop().call_later(
            max(0.0, timer.delay_s), self._fire, key, junction_id, msg)

    def _fire(self, key: tuple[str, TimerKind], junction_id: str, msg: TimerFired) -> None:
        self._handles.pop(key, None)
        self._tell(junction_id, msg)

    def pending(self, junction_id: str) -> list[TimerKind]:
        return [k for (j, k) in self._handles if j == junction_id]

    def cancel_all(self) -> None:
        for h in self._handles.values():
            h.cancel()
        self._handles.clear()
