"""API tests: the HTTP contract (status codes, uniform error body, validation, CORS, SSE).

Most tests run the real app in-process (httpx ASGITransport + the real lifespan + real Postgres).
One test starts a real uvicorn server on a free port to check the live SSE stream end to end.
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid

import httpx
import pytest
import uvicorn

from app.api.routes_stream import event_stream
from app.application.errors import Unavailable
from app.infrastructure.controller import SimMode, SimSettings
from app.main import create_app

FAST = {"phase_groups": {"NS": ["NORTH", "SOUTH"], "EW": ["EAST", "WEST"]},
        "yellow_s": 0.2, "all_red_s": 0.1, "min_green_s": 0.3, "max_green_s": 1.0, "ack_timeout_s": 0.3}
UI = "http://localhost:5173"


def make_app(dsn):
    return create_app(dsn, tick_s=0.05, seed_default=True, cors_origins=[UI],
                      runtime_options={"sim_default": SimSettings(SimMode.AUTO_ACK, 10), "ask_timeout_s": 5,
                                       "min_clearance_s": (0, 0)})  # fast 0.2s timings (see FAST)


@pytest.fixture
async def client(dsn):
    app = make_app(dsn)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            c.app = app
            yield c


def event(junction="J", vehicle="FL-1", seq=1, *, event_type="VEHICLE_ARRIVED", direction="NORTH",
          vtype="FORKLIFT", event_id=None, **override):
    body = {"event_id": event_id or str(uuid.uuid4()), "junction_id": junction, "direction": direction,
            "event_type": event_type, "vehicle_id": vehicle, "vehicle_type": vtype, "sequence_no": seq,
            "timestamp": "2026-12-06T10:00:00Z"}
    return body | override


def assert_error(r: httpx.Response, status: int, code: str):
    assert r.status_code == status, r.text
    body = r.json()
    assert set(body) == {"error"} and set(body["error"]) == {"code", "message", "details"}, body
    assert body["error"]["code"] == code, body
    return body["error"]


async def wait_green(c, jid="J", timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s = (await c.get(f"/api/junctions/{jid}")).json()
        if s["mode"] == "AUTOMATIC" and s["actual_stage"] == "GREEN" and s["pending"] is None:
            return s
        await asyncio.sleep(0.02)
    raise AssertionError(f"{jid} never reached stable green")


async def green_junction(c, jid="J"):
    r = await c.post("/api/junctions", json={"id": jid, "name": "Test", "config": FAST})
    assert r.status_code == 201, r.text
    return await wait_green(c, jid)


def other_direction(state):
    return "NORTH" if state["actual_group"] == "EW" else "EAST"


# ---------------------------------------------------------------- system / junctions ----------
async def test_health_and_seeded_junction(client):
    r = await client.get("/api/health")
    assert r.status_code == 200 and r.json()["status"] == "ok" and r.json()["junctions"] == 1
    listing = (await client.get("/api/junctions")).json()
    assert [j["junction_id"] for j in listing] == ["A"] and "queues" not in listing[0]   # summary only
    a = (await client.get("/api/junctions/A")).json()
    assert a["controller_sim"] == {"mode": "AUTO_ACK", "delay_ms": 10}
    assert set(a["desired_signals"]) == {"NORTH", "SOUTH", "EAST", "WEST"} and "last_seq" not in a


async def test_create_junction_and_its_errors(client):
    r = await client.post("/api/junctions", json={"id": "B", "name": "Bay 2", "config": FAST})
    assert r.status_code == 201
    assert r.json()["mode"] == "DEGRADED" and r.json()["config"]["yellow_s"] == 0.2
    assert_error(await client.post("/api/junctions", json={"id": "B", "name": "x", "config": FAST}),
                 409, "JUNCTION_EXISTS")
    overlap = {"phase_groups": {"N1": ["NORTH", "SOUTH"], "N2": ["NORTH", "EAST"]}}
    assert_error(await client.post("/api/junctions", json={"id": "C", "name": "x", "config": overlap}),
                 400, "INVALID_CONFIG")                                    # domain rule
    err = assert_error(await client.post("/api/junctions", json={"id": "C", "name": "x", "config": {}}),
                       400, "VALIDATION_ERROR")                             # transport rule
    assert err["details"]["errors"][0]["field"] == "config.phase_groups"
    assert_error(await client.post("/api/junctions", json={"id": "bad id/../", "name": "x", "config": FAST}),
                 400, "VALIDATION_ERROR")
    assert_error(await client.post("/api/junctions", json={"id": "D", "name": "x", "config": FAST, "typo": 1}),
                 400, "VALIDATION_ERROR")                                   # unknown fields are errors
    r = await client.post("/api/junctions", content=b"{not json", headers={"Content-Type": "application/json"})
    err = assert_error(r, 400, "VALIDATION_ERROR")
    assert err["details"]["errors"][0] == {"field": "body", "problem": "invalid JSON at character 1"}


async def test_unknown_junction_and_route(client):
    assert_error(await client.get("/api/junctions/NOPE"), 404, "JUNCTION_NOT_FOUND")
    assert_error(await client.get("/api/nothing-here"), 404, "NOT_FOUND")
    assert_error(await client.post("/api/telemetry/events", json=event("NOPE")), 404, "JUNCTION_NOT_FOUND")


# ---------------------------------------------------------------- telemetry -------------------
async def test_telemetry_status_codes(client):
    await client.post("/api/junctions", json={"id": "J", "name": "J", "config": FAST})
    ev = event(vehicle="T1", seq=5, vtype="TRUCK")
    r = await client.post("/api/telemetry/events", json=ev)
    assert r.status_code == 202 and r.json() == {"status": "accepted",
                                                  "queue_sizes": {"NORTH": 1, "SOUTH": 0, "EAST": 0, "WEST": 0}}
    r = await client.post("/api/telemetry/events", json=ev)
    assert r.status_code == 200 and r.json()["status"] == "duplicate"
    assert_error(await client.post("/api/telemetry/events", json=ev | {"sequence_no": 6}), 409, "EVENT_ID_CONFLICT")
    r = await client.post("/api/telemetry/events", json=event(vehicle="T1", seq=4))      # older seq
    assert r.status_code == 202 and r.json()["status"] == "stale_ignored"


@pytest.mark.parametrize("override, field", [
    ({"timestamp": "2026-12-06T10:00:00"}, "timestamp"),          # no timezone
    ({"sequence_no": -1}, "sequence_no"),
    ({"vehicle_id": "V\u0000"}, "vehicle_id"),
    ({"vehicle_id": "x" * 129}, "vehicle_id"),
    ({"direction": "UP"}, "direction"),
    ({"vehicle_type": "BICYCLE"}, "vehicle_type"),
    ({"event_type": "VEHICLE_PARKED"}, "event_type"),
])
async def test_bad_telemetry_is_400_with_the_field_name(client, override, field):
    err = assert_error(await client.post("/api/telemetry/events", json=event("A") | override), 400, "VALIDATION_ERROR")
    assert err["details"]["errors"][0]["field"] == field


async def test_direction_the_junction_does_not_have_is_400_from_the_domain(client):
    t = {"phase_groups": {"MAIN": ["NORTH", "SOUTH"], "SIDE": ["EAST"]}}       # T-junction: no WEST
    await client.post("/api/junctions", json={"id": "T", "name": "T", "config": t})
    assert_error(await client.post("/api/telemetry/events", json=event("T", direction="WEST")), 400, "UNKNOWN_DIRECTION")


# ---------------------------------------------------------------- commands --------------------
async def test_manual_commands_status_codes(client):
    s = await green_junction(client)
    await client.put("/api/junctions/J/controller-sim", json={"mode": "MANUAL"})      # freeze in YELLOW
    body = {"command": "MANUAL_GREEN_REQUEST", "direction": other_direction(s), "operator_id": "op-7",
            "duration_s": 60, "request_id": "r1"}
    r = await client.post("/api/junctions/J/commands", json=body)
    assert r.status_code == 202 and r.json()["status"] == "accepted"
    assert r.json()["state"]["mode"] == "MANUAL" and r.json()["state"]["desired_stage"] == "YELLOW"
    r = await client.post("/api/junctions/J/commands", json=body)
    assert r.status_code == 200 and r.json()["status"] == "duplicate"                 # same request_id
    r = await client.post("/api/junctions/J/commands", json=body | {"request_id": "r2"})
    assert r.status_code == 202 and r.json()["status"] == "extended" and r.json()["expires_at"]
    err = assert_error(await client.post("/api/junctions/J/commands",
                                         json=body | {"direction": "EAST" if s["actual_group"] == "EW" else "NORTH",   # the other group
                                                      "request_id": "r3"}), 409, "TRANSITION_IN_PROGRESS")
    assert err["message"]


async def test_command_validation_and_noops(client):
    await green_junction(client)
    r = await client.post("/api/junctions/J/commands", json={"command": "RESET", "operator_id": "op"})
    assert r.status_code == 200 and r.json()["status"] == "noop" and r.json()["message"]
    r = await client.post("/api/junctions/J/commands", json={"command": "RETURN_TO_AUTOMATIC", "operator_id": "op"})
    assert r.status_code == 200 and r.json()["status"] == "noop"
    assert_error(await client.post("/api/junctions/J/commands", json={"command": "RESET"}), 400, "VALIDATION_ERROR")
    assert_error(await client.post("/api/junctions/J/commands", json={"command": "SET_GREEN", "operator_id": "op"}),
                 400, "VALIDATION_ERROR")                                   # no endpoint sets a colour
    assert_error(await client.post("/api/junctions/J/commands",
                                   json={"command": "MANUAL_GREEN_REQUEST", "direction": "EAST",
                                         "operator_id": "op", "duration_s": 9999}), 400, "INVALID_DURATION")


# ---------------------------------------------------------------- controller ------------------
async def test_controller_reply_endpoint(client):
    s = await green_junction(client)
    err = assert_error(await client.post("/api/controller/ack", json={"junction_id": "J", "result": "ACK"}),
                       409, "NO_PENDING_COMMAND")
    assert err["details"] == {"pending_command_id": None}
    r = await client.put("/api/junctions/J/controller-sim", json={"mode": "MANUAL"})
    assert r.json() == {"mode": "MANUAL", "delay_ms": 10}
    await client.post("/api/junctions/J/commands", json={"command": "MANUAL_GREEN_REQUEST",
                                                         "direction": other_direction(s), "operator_id": "op"})
    pending = (await client.get("/api/junctions/J")).json()["pending"]["command_id"]
    assert_error(await client.post("/api/controller/ack", json={"junction_id": "J", "result": "ACK",
                                                                "command_id": "J-c999"}), 409, "STALE_COMMAND")
    r = await client.post("/api/controller/ack", json={"junction_id": "J", "result": "ACK", "command_id": pending})
    assert r.status_code == 202 and r.json()["state"]["actual_stage"] == "YELLOW"
    r = await client.post("/api/controller/ack", json={"junction_id": "J", "result": "OFFLINE", "reason": "cable"})
    assert r.status_code == 202 and r.json()["state"]["mode"] == "FAIL_SAFE"
    history = (await client.get("/api/junctions/J/history", params={"event_type": "STALE_ACK"})).json()["items"]
    assert len(history) == 2                                     # late replies are still audited


async def until(c, pred, jid="J", timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s = (await c.get(f"/api/junctions/{jid}")).json()
        if pred(s):
            return s
        await asyncio.sleep(0.02)
    raise AssertionError(f"{jid}: condition never met")


async def test_delayed_ack_in_time_and_too_late(client):
    """Brief 3D 'delayed ACK' via POST /api/controller/ack. FAST: ack_timeout 0.3s."""
    s = await green_junction(client)
    await client.put("/api/junctions/J/controller-sim", json={"mode": "MANUAL"})     # we are the PLC
    await client.post("/api/junctions/J/commands", json={"command": "MANUAL_GREEN_REQUEST",
                                                         "direction": other_direction(s), "operator_id": "op"})
    yellow_cmd = (await client.get("/api/junctions/J")).json()["pending"]["command_id"]

    # 1) slow but in time (100 ms < 300 ms): answered at once with 202 "scheduled", confirmed later
    r = await client.post("/api/controller/ack", json={"junction_id": "J", "result": "ACK", "delay_ms": 100})
    assert r.status_code == 202
    assert r.json()["status"] == "scheduled" and r.json()["command_id"] == yellow_cmd  # bound NOW
    assert r.json()["state"]["pending"]["command_id"] == yellow_cmd                    # not applied yet
    await until(client, lambda s: s["actual_stage"] == "YELLOW")

    # 2) too slow (600 ms > 300 ms): the ALL_RED command times out first -> DEGRADED. The late ACK
    #    still names that command, so it is audited as STALE_ACK and confirms nothing.
    st = await until(client, lambda s: (s["pending"] or {}).get("stage") == "ALL_RED")
    all_red_cmd = st["pending"]["command_id"]
    r = await client.post("/api/controller/ack", json={"junction_id": "J", "result": "ACK", "delay_ms": 600})
    assert r.json()["command_id"] == all_red_cmd
    st = await until(client, lambda s: s["mode"] == "DEGRADED")
    assert st["degraded_reason"] == "ACK_TIMEOUT"
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        stale = (await client.get("/api/junctions/J/history", params={"event_type": "STALE_ACK"})).json()["items"]
        if stale:
            break
        await asyncio.sleep(0.05)
    assert [e["details"]["command_id"] for e in stale] == [all_red_cmd]
    confirmed = (await client.get("/api/junctions/J/history", params={"event_type": "STAGE_CONFIRMED"})).json()["items"]
    assert all_red_cmd not in [e["details"].get("command_id") for e in confirmed]
    st = (await client.get("/api/junctions/J")).json()
    assert st["mode"] == "DEGRADED" and st["actual_stage"] is None          # lamps stay UNKNOWN


async def test_delayed_offline_and_errors(client):
    await green_junction(client)
    ack = {"junction_id": "J", "result": "ACK", "delay_ms": 100}
    assert_error(await client.post("/api/controller/ack", json=ack), 409, "NO_PENDING_COMMAND")
    assert_error(await client.post("/api/controller/ack", json={**ack, "junction_id": "NOPE"}), 404, "JUNCTION_NOT_FOUND")
    assert_error(await client.post("/api/controller/ack", json={**ack, "delay_ms": 60_001}), 400, "VALIDATION_ERROR")
    assert_error(await client.post("/api/controller/ack", json={**ack, "delay_ms": -1}), 400, "VALIDATION_ERROR")
    r = await client.post("/api/controller/ack", json={"junction_id": "J", "result": "OFFLINE", "delay_ms": 100})
    assert r.status_code == 202 and r.json()["status"] == "scheduled"
    assert r.json()["state"]["mode"] == "AUTOMATIC"                                   # not yet
    await until(client, lambda s: s["mode"] == "FAIL_SAFE")


async def test_delayed_ack_with_a_command_id_that_is_not_pending_is_409(client):
    s = await green_junction(client)
    await client.put("/api/junctions/J/controller-sim", json={"mode": "MANUAL"})
    await client.post("/api/junctions/J/commands", json={"command": "MANUAL_GREEN_REQUEST",
                                                         "direction": other_direction(s), "operator_id": "op"})
    err = assert_error(await client.post("/api/controller/ack", json={
        "junction_id": "J", "result": "NACK", "command_id": "J-c999", "delay_ms": 100}), 409, "STALE_COMMAND")
    assert err["details"]["pending_command_id"] is not None


# ---------------------------------------------------------------- history ---------------------
async def test_history_pagination_and_filters(client):
    await client.post("/api/junctions", json={"id": "J", "name": "J", "config": FAST})
    for i in range(5):
        await client.post("/api/telemetry/events", json=event(vehicle=f"V{i}"))
    q = {"event_type": "VEHICLE_ARRIVED", "limit": 2}
    pages, cursor = [], None
    while True:
        r = (await client.get("/api/junctions/J/history", params=q | ({"cursor": cursor} if cursor else {}))).json()
        pages.append(r["items"])
        cursor = r["next_cursor"]
        if cursor is None:
            break
    assert [len(p) for p in pages] == [2, 2, 1]                  # exact: no empty last page
    ids = [row["id"] for p in pages for row in p]
    assert ids == sorted(ids, reverse=True) and len(set(ids)) == 5
    r = await client.get("/api/junctions/J/history", params={"direction": "EAST"})
    assert r.json() == {"items": [], "next_cursor": None}
    r = await client.get("/api/junctions/J/history", params={"from": "2000-01-01T00:00:00Z", "mode": "DEGRADED"})
    assert r.status_code == 200 and all(row["mode"] == "DEGRADED" for row in r.json()["items"])
    assert_error(await client.get("/api/junctions/J/history", params={"limit": 501}), 400, "VALIDATION_ERROR")
    assert_error(await client.get("/api/junctions/J/history", params={"from": "yesterday"}), 400, "VALIDATION_ERROR")


# ---------------------------------------------------------------- errors / CORS ---------------
async def test_unavailable_is_503_with_retry_after_and_bugs_are_500_without_leaks(client, monkeypatch):
    rt = client.app.state.runtime

    async def unavailable(*a, **kw):
        raise Unavailable("JUNCTION_TIMEOUT", "slow")

    monkeypatch.setattr(rt, "ask", unavailable)
    r = await client.post("/api/telemetry/events", json=event("A"))
    assert_error(r, 503, "JUNCTION_TIMEOUT")
    assert r.headers["retry-after"] == "1"

    async def bug(*a, **kw):
        raise RuntimeError("secret SQL here")

    monkeypatch.setattr(rt, "ask", bug)
    r = await client.post("/api/telemetry/events", json=event("A"), headers={"Origin": UI})
    assert_error(r, 500, "INTERNAL_ERROR")
    assert "secret" not in r.text
    # the browser can only read the error body if the 500 also carries the CORS header
    assert r.headers["access-control-allow-origin"] == UI


async def test_cors_allows_only_the_ui_origin(client):
    pre = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "content-type"}
    r = await client.options("/api/telemetry/events", headers={"Origin": UI} | pre)
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == UI
    r = await client.options("/api/telemetry/events", headers={"Origin": "http://evil.example"} | pre)
    assert "access-control-allow-origin" not in r.headers


async def test_openapi_documents_400_not_422(client):
    spec = (await client.get("/openapi.json")).json()
    ops = [op for path in spec["paths"].values() for op in path.values()]
    assert not any("422" in op["responses"] for op in ops)
    assert "400" in spec["paths"]["/api/telemetry/events"]["post"]["responses"]


# ---------------------------------------------------------------- SSE -------------------------
async def test_stream_generator_snapshot_then_live_events_never_older_state(client):
    rt = client.app.state.runtime
    await client.post("/api/junctions", json={"id": "J", "name": "J", "config": FAST})
    gen = event_stream(rt, "J", keepalive_s=0.05)
    assert await anext(gen) == "retry: 2000\n\n"
    first = await anext(gen)
    assert first.startswith("event: state\n")
    seen = json.loads(first.split("data: ", 1)[1])["version"]
    await client.post("/api/telemetry/events", json=event(vehicle="S1"))
    kinds, versions = set(), []
    for _ in range(40):
        chunk = await anext(gen)
        if chunk.startswith(": keepalive"):
            kinds.add("keepalive")
            if {"audit", "state", "keepalive"} <= kinds:
                break
            continue
        kind, data = chunk.split("\n", 1)
        kinds.add(kind.removeprefix("event: "))
        if kind == "event: state":
            versions.append(json.loads(data.removeprefix("data: "))["version"])
    assert {"audit", "state", "keepalive"} <= kinds
    assert all(v > seen for v in versions) and versions == sorted(versions)
    await gen.aclose()
    assert rt.bus.subscriber_count("J") == 0                    # unsubscribed on close


async def test_real_server_streams_sse_over_http(dsn):
    """End to end over a real socket: uvicorn + EventSource-style read + CORS header."""
    app = make_app(dsn)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    task = asyncio.create_task(server.serve())
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=5) as c:
            async with c.stream("GET", "/api/junctions/A/stream", headers={"Origin": UI}) as r:
                assert r.status_code == 200
                assert r.headers["content-type"].startswith("text/event-stream")
                assert r.headers["access-control-allow-origin"] == UI
                lines = r.aiter_lines()
                got = []
                async for line in lines:
                    got.append(line)
                    if line.startswith("data: "):
                        break
                assert "event: state" in got and json.loads(got[-1][6:])["junction_id"] == "A"
            await asyncio.sleep(0.3)
            assert app.state.runtime.bus.subscriber_count("A") == 0   # closed tab -> no leaked queue
            assert_error(await c.get("/api/junctions/NOPE/stream"), 404, "JUNCTION_NOT_FOUND")
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 10)


async def test_stream_resync_sends_a_fresh_snapshot(client):
    """A client that fell behind (its bounded queue overflowed) gets a full state, not a gap."""
    rt = client.app.state.runtime
    gen = event_stream(rt, "A", keepalive_s=5)
    await anext(gen)                                            # retry:
    await anext(gen)                                            # snapshot
    rt.bus.publish("A", {"type": "resync"})
    chunk = await anext(gen)
    assert chunk.startswith("event: state\n") and json.loads(chunk.split("data: ", 1)[1])["junction_id"] == "A"
    await gen.aclose()
