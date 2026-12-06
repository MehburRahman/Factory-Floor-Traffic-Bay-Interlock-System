"""Pydantic models = the HTTP contract. They live ONLY in the api layer (the domain never sees them).

Validation here mirrors the domain's own rules (C26) so clients get a precise 400 with the field
name; the domain still checks again, because other adapters (MQTT, tests) skip this layer.
Every model forbids unknown fields: a typo like "durationS" must be an error, not silently ignored.
"""
from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import AfterValidator, AwareDatetime, BaseModel, ConfigDict, Field, StringConstraints

from app.domain.enums import Direction, TelemetryType, VehicleType
from app.infrastructure.controller import SimMode

MAX_ID = 128


def _printable(v: str) -> str:
    if not v.isprintable():
        raise ValueError("must contain only printable characters")
    return v


def _no_nul(v: str) -> str:
    if "\x00" in v:
        raise ValueError("must not contain NUL characters")
    return v


Id = Annotated[str, StringConstraints(min_length=1, max_length=MAX_ID), AfterValidator(_printable)]
# Junction ids appear in URLs, so they are stricter: letters, digits, '-' and '_' only.
JunctionId = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
Reason = Annotated[str, StringConstraints(max_length=500), AfterValidator(_no_nul)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---------------------------------------------------------------- junctions -------------------
class ConfigIn(_Strict):
    """Only phase_groups is required; omitted timings take the domain defaults (single source of truth)."""
    phase_groups: dict[Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,32}$")], list[Direction]] = Field(
        examples=[{"NS": ["NORTH", "SOUTH"], "EW": ["EAST", "WEST"]}])
    yellow_s: float | None = Field(None, gt=0, le=60, description="Minimum 5 (mandatory clearance, rejected as INVALID_CONFIG)")
    all_red_s: float | None = Field(None, gt=0, le=60, description="Minimum 2 (mandatory clearance, rejected as INVALID_CONFIG)")
    min_green_s: float | None = Field(None, gt=0, le=3600)
    max_green_s: float | None = Field(None, gt=0, le=3600)
    ack_timeout_s: float | None = Field(None, gt=0, le=60)
    starvation_s: float | None = Field(None, gt=0, le=3600)
    manual_max_s: float | None = Field(None, gt=0, le=3600)
    emergency_max_s: float | None = Field(None, gt=0, le=3600)
    seq_memory_s: float | None = Field(None, gt=0, le=86400)


class JunctionCreate(_Strict):
    id: JunctionId = Field(examples=["B"])
    name: Annotated[str, StringConstraints(min_length=1, max_length=100), AfterValidator(_printable)] = Field(
        examples=["Bay 2 crossing"])
    config: ConfigIn


# ---------------------------------------------------------------- telemetry -------------------
class TelemetryIn(_Strict):
    event_id: Id = Field(examples=["c2f1b7e0-5d1c-4d7a-9a51-0e9c1f0b7a11"])
    junction_id: JunctionId = Field(examples=["A"])          # A: added to the brief's payload (routing)
    direction: Direction                                     # A: added (which approach the vehicle is on)
    event_type: TelemetryType
    vehicle_id: Id = Field(examples=["FL-12"])
    vehicle_type: VehicleType
    sequence_no: int = Field(ge=0, le=2**53, examples=[41])  # <= 2^53: exact in JavaScript too
    timestamp: AwareDatetime = Field(examples=["2026-12-06T10:00:00Z"])   # timezone is required


class TelemetryOut(BaseModel):
    status: Literal["accepted", "duplicate", "stale_ignored", "fail_safe"]
    queue_sizes: dict[str, int]


# ---------------------------------------------------------------- commands --------------------
class ManualGreenIn(_Strict):
    command: Literal["MANUAL_GREEN_REQUEST"]
    direction: Direction
    operator_id: Id
    duration_s: float | None = Field(None, gt=0, examples=[60])
    request_id: Id | None = Field(None, description="Idempotency key: the same request again -> 200 duplicate")


class ReturnToAutomaticIn(_Strict):
    command: Literal["RETURN_TO_AUTOMATIC"]
    operator_id: Id


class ResetIn(_Strict):
    command: Literal["RESET"]
    operator_id: Id


CommandIn = Annotated[ManualGreenIn | ReturnToAutomaticIn | ResetIn, Field(discriminator="command")]


class CommandOut(BaseModel):
    status: str
    message: str | None = None
    expires_at: str | None = None
    state: dict[str, Any]


# ---------------------------------------------------------------- controller ------------------
class ControllerReplyIn(_Strict):
    junction_id: JunctionId
    result: Literal["ACK", "NACK", "OFFLINE"]
    command_id: Id | None = Field(None, description="Omit = the currently pending command")
    reason: Reason = ""
    delay_ms: int = Field(0, ge=0, le=60_000, description=(
        "Simulate a SLOW controller: the reply is delivered after delay_ms (non-blocking, answer 202 "
        "'scheduled'). It is bound NOW to the command pending now. Longer than the junction's "
        "ack_timeout_s -> the junction goes DEGRADED first, and the late reply is audited as STALE_ACK."))


class ControllerSimIn(_Strict):
    mode: SimMode
    delay_ms: int | None = Field(None, ge=0, le=60_000, description="Default: 200 (AUTO_ACK), 5000 (DELAYED)")


class ControllerSimOut(BaseModel):
    mode: SimMode
    delay_ms: int


# ---------------------------------------------------------------- errors / history ------------
class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict[str, Any] = {}


class ErrorOut(BaseModel):
    error: ErrorBody


class HistoryOut(BaseModel):
    items: list[dict[str, Any]]
    next_cursor: int | None = Field(None, description="Pass as ?cursor= for the next (older) page")
