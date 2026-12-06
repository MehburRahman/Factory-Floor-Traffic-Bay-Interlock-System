"""Junctions: create, read, operator commands, audit history, simulator setting."""
from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Query, Response, status
from pydantic import AwareDatetime

from app.domain.enums import Direction, Mode
from app.domain.messages import ManualGreenRequest, Message, Reset, ReturnToAutomatic
from app.domain.models import JunctionConfig

from .deps import ERRORS, JunctionPath, RuntimeDep, junction_out, set_status
from .schemas import (CommandIn, CommandOut, ControllerSimIn, ControllerSimOut, HistoryOut, JunctionCreate,
                      ManualGreenIn, ReturnToAutomaticIn)

router = APIRouter(prefix="/api/junctions", tags=["junctions"], responses=ERRORS)


@router.post("", status_code=status.HTTP_201_CREATED, summary="Create a junction")
async def create_junction(body: JunctionCreate, rt: RuntimeDep) -> dict[str, Any]:
    """Starts in DEGRADED/STARTUP_SYNC and syncs through ALL_RED before its first green."""
    timings = body.config.model_dump(exclude={"phase_groups"}, exclude_none=True)
    config = JunctionConfig(phase_groups={g: tuple(d) for g, d in body.config.phase_groups.items()},
                            **timings)                       # semantic checks -> InvalidInput -> 400
    await rt.create_junction(body.id, body.name, config)
    return junction_out(rt, body.id)


@router.get("", summary="List junctions with mode + summary")
async def list_junctions(rt: RuntimeDep) -> list[dict[str, Any]]:
    keys = ("junction_id", "name", "mode", "desired_stage", "desired_group", "actual_stage", "actual_group",
            "controller_status", "degraded_reason", "queue_sizes", "version")
    return [{k: v[k] for k in keys} for v in rt.views()]


@router.get("/{junction_id}", summary="Full current state of one junction")
async def get_junction(junction_id: JunctionPath, rt: RuntimeDep) -> dict[str, Any]:
    return junction_out(rt, junction_id)


@router.post("/{junction_id}/commands", response_model=CommandOut, response_model_exclude_none=True,
             summary="Operator command: MANUAL_GREEN_REQUEST, RETURN_TO_AUTOMATIC or RESET")
async def command(junction_id: JunctionPath, body: CommandIn, rt: RuntimeDep, response: Response) -> dict[str, Any]:
    """202 = applied (accepted / extended). 200 = nothing to do (duplicate request_id, or no-op).
    409 = refused, e.g. TRANSITION_IN_PROGRESS, EMERGENCY_ACTIVE, SAFE_MODE_ACTIVE."""
    msg: Message
    match body:
        case ManualGreenIn():
            msg = ManualGreenRequest(body.direction, body.operator_id, body.duration_s, body.request_id)
        case ReturnToAutomaticIn():
            msg = ReturnToAutomatic(body.operator_id)
        case _:
            msg = Reset(body.operator_id)
    result = await rt.ask(junction_id, msg)
    result.setdefault("status", "accepted")
    set_status(response, result["status"])
    return {**result, "state": junction_out(rt, junction_id)}


@router.get("/{junction_id}/history", response_model=HistoryOut, summary="Audit log, newest first, paginated")
async def history(
    junction_id: JunctionPath, rt: RuntimeDep,
    event_type: Annotated[str | None, Query(max_length=64, examples=["TRANSITION_STARTED"])] = None,
    direction: Direction | None = None,
    mode: Mode | None = None,
    ts_from: Annotated[AwareDatetime | None, Query(alias="from")] = None,
    ts_to: Annotated[AwareDatetime | None, Query(alias="to")] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    cursor: Annotated[int | None, Query(ge=1, description="next_cursor from the previous page")] = None,
) -> dict[str, Any]:
    # Fetch one extra row: tells us exactly whether an older page exists (no empty last page).
    rows = await rt.audit(junction_id, event_type=event_type, direction=direction, mode=mode,
                          ts_from=ts_from, ts_to=ts_to, before_id=cursor, limit=limit + 1)
    more = len(rows) > limit
    rows = rows[:limit]
    return {"items": rows, "next_cursor": rows[-1]["id"] if more else None}


@router.put("/{junction_id}/controller-sim", response_model=ControllerSimOut,
            summary="Simulated controller: AUTO_ACK / AUTO_ACK_DELAYED / MANUAL")
async def controller_sim(junction_id: JunctionPath, body: ControllerSimIn, rt: RuntimeDep) -> ControllerSimOut:
    rt.actor(junction_id)                                    # 404 if unknown
    s = rt.controller.configure(junction_id, body.mode, body.delay_ms)
    return ControllerSimOut(mode=s.mode, delay_ms=s.delay_ms)
