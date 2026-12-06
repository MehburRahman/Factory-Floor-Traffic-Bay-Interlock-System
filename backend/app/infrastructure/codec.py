"""JunctionState <-> plain JSON-compatible dicts (what goes into the JSONB columns).

This lives in infrastructure, not domain: HOW state is stored is an adapter concern. The domain
only knows its dataclasses. Round-trip must be exact (tested): decode(encode(s)) == s.
Config is stored in its own column, so the state document does not repeat it.
"""
from __future__ import annotations

from dataclasses import fields
from datetime import datetime
from typing import Any

from app.domain.enums import ControllerStatus, Direction, Mode, Stage, VehicleType
from app.domain.models import (EmergencyRequest, JunctionConfig, JunctionState, ManualOverride,
                               PendingCommand, SeqMark, Vehicle)

_CONFIG_SCALARS = tuple(f.name for f in fields(JunctionConfig) if f.name != "phase_groups")


def _dt(v: datetime | None) -> str | None:
    return v.isoformat() if v is not None else None


def _parse_dt(v: str | None) -> datetime | None:
    return datetime.fromisoformat(v) if v is not None else None


def _opt(enum, v):
    return enum(v) if v is not None else None


# ---------------------------------------------------------------- config ----------------------
def config_to_json(c: JunctionConfig) -> dict[str, Any]:
    return {"phase_groups": {g: [str(d) for d in dirs] for g, dirs in c.phase_groups.items()},
            **{k: getattr(c, k) for k in _CONFIG_SCALARS}}


def config_from_json(d: dict[str, Any]) -> JunctionConfig:
    # Unknown keys are ignored, missing ones take defaults -> old rows survive new config fields.
    return JunctionConfig(phase_groups=d["phase_groups"], **{k: d[k] for k in _CONFIG_SCALARS if k in d})


# ---------------------------------------------------------------- state -----------------------
def state_to_json(s: JunctionState) -> dict[str, Any]:
    p, m = s.pending, s.manual
    return {
        "junction_id": s.junction_id,
        "name": s.name,
        "mode": s.mode,
        "desired_stage": s.desired_stage,
        "desired_group": s.desired_group,
        "actual_stage": s.actual_stage,
        "actual_group": s.actual_group,
        "target_group": s.target_group,
        "stage_started_at": _dt(s.stage_started_at),
        "transition_id": s.transition_id,
        "controller_status": s.controller_status,
        "pending": None if p is None else {
            "command_id": p.command_id, "stage": p.stage, "group": p.group,
            "sent_at": _dt(p.sent_at), "deadline": _dt(p.deadline)},
        "command_seq": s.command_seq,
        "queues": {str(d): [{"vehicle_id": v.vehicle_id, "vehicle_type": v.vehicle_type,
                             "direction": v.direction, "arrived_at": _dt(v.arrived_at)} for v in q]
                   for d, q in s.queues.items()},
        "last_seq": {vid: [mk.seq, _dt(mk.seen_at)] for vid, mk in s.last_seq.items()},
        "manual": None if m is None else {
            "group": m.group, "direction": m.direction, "operator_id": m.operator_id,
            "expires_at": _dt(m.expires_at), "request_id": m.request_id},
        "emergencies": [{"vehicle_id": e.vehicle_id, "direction": e.direction, "group": e.group,
                         "requested_at": _dt(e.requested_at), "served_from": _dt(e.served_from)}
                        for e in s.emergencies],
        "degraded_reason": s.degraded_reason,
    }


def state_from_json(d: dict[str, Any], config: JunctionConfig) -> JunctionState:
    p, m = d["pending"], d["manual"]
    return JunctionState(
        junction_id=d["junction_id"],
        name=d["name"],
        config=config,
        mode=Mode(d["mode"]),
        desired_stage=Stage(d["desired_stage"]),
        desired_group=d["desired_group"],
        actual_stage=_opt(Stage, d["actual_stage"]),
        actual_group=d["actual_group"],
        target_group=d["target_group"],
        stage_started_at=_parse_dt(d["stage_started_at"]),
        transition_id=d["transition_id"],
        controller_status=ControllerStatus(d["controller_status"]),
        pending=None if p is None else PendingCommand(
            p["command_id"], Stage(p["stage"]), p["group"], _parse_dt(p["sent_at"]), _parse_dt(p["deadline"])),
        command_seq=d["command_seq"],
        queues={Direction(k): tuple(Vehicle(v["vehicle_id"], VehicleType(v["vehicle_type"]),
                                            Direction(v["direction"]), _parse_dt(v["arrived_at"])) for v in q)
                for k, q in d["queues"].items()},
        last_seq={vid: SeqMark(seq, _parse_dt(ts)) for vid, (seq, ts) in d["last_seq"].items()},
        manual=None if m is None else ManualOverride(
            m["group"], Direction(m["direction"]), m["operator_id"], _parse_dt(m["expires_at"]), m["request_id"]),
        emergencies=tuple(EmergencyRequest(e["vehicle_id"], Direction(e["direction"]), e["group"],
                                           _parse_dt(e["requested_at"]), _parse_dt(e["served_from"]))
                          for e in d["emergencies"]),
        degraded_reason=d["degraded_reason"],
    )
