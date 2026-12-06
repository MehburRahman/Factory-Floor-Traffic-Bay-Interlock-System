"""Sensor telemetry: idempotent (event_id) and order-safe (sequence_no per vehicle)."""
from __future__ import annotations

from fastapi import APIRouter, Response

from app.domain.messages import Telemetry

from .deps import ERRORS, RuntimeDep, set_status
from .schemas import TelemetryIn, TelemetryOut

router = APIRouter(prefix="/api/telemetry", tags=["telemetry"], responses=ERRORS)


@router.post("/events", response_model=TelemetryOut, status_code=202, summary="Vehicle ARRIVED / CLEARED")
async def post_event(body: TelemetryIn, rt: RuntimeDep, response: Response) -> TelemetryOut:
    """202 accepted / stale_ignored (older sequence_no for that vehicle, audited).
    200 duplicate (same event_id, same payload). 409 EVENT_ID_CONFLICT (same id, different payload)."""
    msg = Telemetry(body.event_id, body.event_type, body.direction, body.vehicle_id, body.vehicle_type,
                    body.sequence_no, body.timestamp)
    result = await rt.ask(body.junction_id, msg)            # unknown junction -> 404
    set_status(response, result["status"])
    sizes = rt.actor(body.junction_id).snapshot.state.queue_sizes()
    return TelemetryOut(status=result["status"], queue_sizes={str(d): n for d, n in sizes.items()})
