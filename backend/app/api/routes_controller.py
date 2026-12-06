"""Controller replies. The simulator posts the same messages internally; a real PLC adapter
(or an operator clicking ACK/NACK/OFFLINE in the UI) uses this endpoint."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, status

from app.application.controller_replies import controller_reply as reply

from .deps import ERRORS, RuntimeDep, junction_out
from .schemas import ControllerReplyIn

router = APIRouter(prefix="/api/controller", tags=["controller"], responses=ERRORS)


@router.post("/ack", status_code=status.HTTP_202_ACCEPTED, summary="Controller reply: ACK / NACK / OFFLINE (optionally delayed)")
async def controller_reply(body: ControllerReplyIn, rt: RuntimeDep) -> dict[str, Any]:
    """command_id omitted = the currently pending command.
    409 NO_PENDING_COMMAND / STALE_COMMAND when there is nothing to answer — the late reply is
    still recorded in the audit log (STALE_ACK / STALE_NACK), as a real PLC's late reply would be.

    delay_ms > 0 simulates a slow controller: 202 {"status": "scheduled"} at once, the reply arrives
    later through the junction's mailbox. ACK/NACK are bound to the command pending NOW, so a slow
    reply can never confirm a newer command it never saw."""
    out = await reply(rt, body.junction_id, body.result, body.command_id, body.reason, body.delay_ms)
    return {**out, "state": junction_out(rt, body.junction_id)}
