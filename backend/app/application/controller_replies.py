"""Controller replies (ACK / NACK / OFFLINE, optionally delayed): ONE implementation shared by every
transport (REST POST /api/controller/ack and the MQTT topic <prefix>/controller/ack)."""
from __future__ import annotations

from typing import Any

from app.domain.errors import CommandRejected
from app.domain.messages import ControllerAck, ControllerNack, ControllerOffline, Message

from .runtime import Runtime


def _message(result: str, command_id: str | None, reason: str) -> Message:
    match result:
        case "ACK":
            return ControllerAck(command_id)
        case "NACK":
            return ControllerNack(command_id, reason)
        case _:
            return ControllerOffline(reason)


def _not_pending(command_id: str | None, pending_id: str | None) -> CommandRejected:
    return CommandRejected(
        "NO_PENDING_COMMAND" if command_id is None else "STALE_COMMAND",
        "No command is waiting for a reply." if pending_id is None
        else f"Command {command_id} is not the pending command.",
        {"pending_command_id": pending_id})


async def controller_reply(rt: Runtime, junction_id: str, result: str, command_id: str | None = None,
                           reason: str = "", delay_ms: int = 0) -> dict[str, Any]:
    """command_id omitted = the currently pending command. 409 NO_PENDING_COMMAND / STALE_COMMAND
    when there is nothing to answer; the late reply is still audited (STALE_ACK / STALE_NACK).

    delay_ms > 0 simulates a slow controller: {"status": "scheduled"} at once, the reply arrives later
    through the junction's mailbox. ACK/NACK are bound to the command pending NOW, so a slow reply can
    never confirm a newer command it never saw."""
    if delay_ms > 0:
        pending = rt.actor(junction_id).snapshot.state.pending            # NotFound for an unknown junction
        if result != "OFFLINE":
            pending_id = pending.command_id if pending else None
            if pending_id is None or (command_id is not None and command_id != pending_id):
                raise _not_pending(command_id, pending_id)
            command_id = pending_id
        rt.controller.reply_later(junction_id, _message(result, command_id, reason), delay_ms)
        return {"status": "scheduled", "command_id": command_id, "deliver_in_ms": delay_ms}

    out = await rt.ask(junction_id, _message(result, command_id, reason))
    if out.get("status") == "stale_ignored":
        pending = rt.actor(junction_id).snapshot.state.pending
        raise _not_pending(command_id, pending.command_id if pending else None)
    return {"status": out.get("status", "accepted")}
