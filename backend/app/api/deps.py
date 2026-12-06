"""Small helpers shared by the routers."""
from __future__ import annotations

from dataclasses import asdict
from typing import Annotated, Any

from fastapi import Depends, Path, Request, Response

from app.application.runtime import Runtime

from .schemas import ErrorOut


def get_runtime(request: Request) -> Runtime:
    return request.app.state.runtime


RuntimeDep = Annotated[Runtime, Depends(get_runtime)]
JunctionPath = Annotated[str, Path(pattern=r"^[A-Za-z0-9_-]{1,64}$", description="Junction id, e.g. A")]

# Documented on every route in /docs, so clients see the error shape and codes.
ERRORS: dict[int | str, dict[str, Any]] = {
    400: {"model": ErrorOut, "description": "Invalid input (VALIDATION_ERROR, UNKNOWN_DIRECTION, ...)"},
    404: {"model": ErrorOut, "description": "JUNCTION_NOT_FOUND"},
    409: {"model": ErrorOut, "description": "Refused by a safety/business rule (code says why)"},
    503: {"model": ErrorOut, "description": "Temporarily unavailable; retry with the same idempotency key"},
}

# Idempotent outcomes (nothing new happened) answer 200; anything that was applied/queued answers 202.
UNCHANGED = {"duplicate", "noop"}


def set_status(response: Response, status: str) -> None:
    response.status_code = 200 if status in UNCHANGED else 202


def junction_out(rt: Runtime, junction_id: str) -> dict[str, Any]:
    """Full junction view + the simulator setting (the UI shows and changes it)."""
    view = rt.view(junction_id)
    view["controller_sim"] = asdict(rt.controller.settings(junction_id))
    # Lets the UI correct for browser-vs-server clock skew in its countdowns ("YELLOW 3s left").
    view["server_time"] = rt.clock.now().isoformat()
    return view
