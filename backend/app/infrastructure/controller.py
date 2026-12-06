"""Simulated PLC / signal controller adapter.

The backend never switches lamps itself: it SENDS a command and waits for the controller's reply,
which comes back as a message through the junction's mailbox (exactly like POST /api/controller/ack).

Per junction sim mode (kept in memory; after a restart every junction is AUTO_ACK again):
  AUTO_ACK          ACK after delay_ms (default 200 ms) -> the junction runs by itself
  AUTO_ACK_DELAYED  ACK after delay_ms (e.g. 5000 > ack_timeout) -> demonstrates timeout/DEGRADED
  MANUAL            no reply; the operator presses ACK / NACK / OFFLINE in the UI
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from enum import StrEnum

from app.domain.effects import SendToController
from app.domain.messages import ControllerAck, Message

from .timers import Tell


class SimMode(StrEnum):
    AUTO_ACK = "AUTO_ACK"
    AUTO_ACK_DELAYED = "AUTO_ACK_DELAYED"
    MANUAL = "MANUAL"


@dataclass(frozen=True, slots=True)
class SimSettings:
    mode: SimMode = SimMode.AUTO_ACK
    delay_ms: int = 200


class SimulatedController:
    def __init__(self, tell: Tell, default: SimSettings = SimSettings()):
        self._tell = tell
        self._default = default
        self._settings: dict[str, SimSettings] = {}
        self.last_command: dict[str, SendToController] = {}

    def settings(self, junction_id: str) -> SimSettings:
        return self._settings.get(junction_id, self._default)

    def configure(self, junction_id: str, mode: SimMode, delay_ms: int | None = None) -> SimSettings:
        if delay_ms is None:
            delay_ms = 5000 if mode == SimMode.AUTO_ACK_DELAYED else self._default.delay_ms
        if delay_ms < 0:
            raise ValueError("delay_ms must be >= 0")
        self._settings[junction_id] = SimSettings(mode, delay_ms)
        return self._settings[junction_id]

    def send(self, junction_id: str, command: SendToController) -> None:
        """Non-blocking: schedules the (simulated) reply and returns immediately."""
        self.last_command[junction_id] = command
        s = self.settings(junction_id)
        if s.mode == SimMode.MANUAL:
            return
        self.reply_later(junction_id, ControllerAck(command.command_id), s.delay_ms)

    def reply_later(self, junction_id: str, reply: Message, delay_ms: int) -> None:
        """Deliver a controller reply after delay_ms, non-blocking (no sleep, no task): it lands in the
        junction's mailbox like any other message. Used by the simulator and by a delayed
        POST /api/controller/ack. After shutdown the tell is ignored (unknown junction)."""
        asyncio.get_running_loop().call_later(delay_ms / 1000, self._tell, junction_id, reply)
