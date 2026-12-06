"""Server-Sent Events: live state + audit for one junction.

Protocol (plan section 14):
    event: state   data: {...full junction view...}     <- first message = snapshot on connect
    event: audit   data: {id, ts, event_type, ...}
    : keepalive                                           <- comment every 15s (proxies drop idle connections)

Ordering detail: we SUBSCRIBE first and take the snapshot second, so nothing that happens in
between is lost. Queued state events older than (or equal to) the snapshot are skipped by
`version`, so the UI can never jump back to an older state. On {"type": "resync"} (this client
fell too far behind, see EventBus) we send a fresh snapshot instead.
"""
from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from app.application.runtime import Runtime

from .deps import ERRORS, JunctionPath, RuntimeDep, junction_out

router = APIRouter(prefix="/api/junctions", tags=["stream"], responses=ERRORS)

KEEPALIVE_S = 15.0


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"


async def event_stream(rt: Runtime, junction_id: str, keepalive_s: float = KEEPALIVE_S) -> AsyncIterator[str]:
    queue = rt.bus.subscribe(junction_id)
    try:
        yield "retry: 2000\n\n"                              # EventSource reconnect delay
        view = junction_out(rt, junction_id)
        last_version = view["version"]
        yield _sse("state", view)
        while True:
            try:
                event = await asyncio.wait_for(queue.get(), keepalive_s)
            except TimeoutError:
                yield ": keepalive\n\n"
                continue
            if event["type"] == "audit":
                yield _sse("audit", event["entry"])
                continue
            if event["type"] == "state" and event["state"]["version"] <= last_version:
                continue                                     # older than what the client has
            view = junction_out(rt, junction_id)             # newest view (+ controller_sim) in both cases
            last_version = view["version"]
            yield _sse("state", view)
    finally:
        rt.bus.unsubscribe(junction_id, queue)               # client gone / server stopping


@router.get("/{junction_id}/stream", summary="Live updates (text/event-stream)",
            response_class=StreamingResponse)
async def stream(junction_id: JunctionPath, rt: RuntimeDep) -> StreamingResponse:
    rt.actor(junction_id)                                    # 404 BEFORE the stream starts
    return StreamingResponse(event_stream(rt, junction_id), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
