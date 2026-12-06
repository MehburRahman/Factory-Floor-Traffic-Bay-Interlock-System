"""MQTT transport: the same messages as REST, through the same actor/transaction/safety path.

Handler tests use a fake MQTT client (no network) and a real Postgres runtime. The live tests at the
end use a real broker on localhost:1883 (`docker compose up -d mqtt`) and are skipped without one.
"""
from __future__ import annotations

import asyncio
import json
import socket
import time
import uuid

import aiomqtt
import httpx
import pytest

from app.application.runtime import Runtime
from app.domain.enums import Direction as D
from app.domain.models import JunctionConfig
from app.infrastructure.controller import SimMode, SimSettings
from app.main import create_app
from app.mqtt.adapter import MqttAdapter

FAST = JunctionConfig(phase_groups={"NS": (D.NORTH, D.SOUTH), "EW": (D.EAST, D.WEST)},
                      yellow_s=0.2, all_red_s=0.1, min_green_s=0.3, max_green_s=1.0, ack_timeout_s=0.3)
P = "itest"


def event(vehicle="TR-1", seq=1, *, event_type="VEHICLE_ARRIVED", direction="NORTH", event_id=None,
          junction="J", **override):
    return {"event_id": event_id or str(uuid.uuid4()), "junction_id": junction, "direction": direction,
            "event_type": event_type, "vehicle_id": vehicle, "vehicle_type": "TRUCK", "sequence_no": seq,
            "timestamp": "2026-12-06T10:00:00Z"} | override


def raw(obj) -> bytes:
    return json.dumps(obj).encode()


class FakeClient:
    def __init__(self):
        self.sent: list[tuple[str, dict, bool]] = []

    async def publish(self, topic, payload, qos=0, retain=False):
        self.sent.append((topic, json.loads(payload), retain))

    def on(self, topic):
        return [body for t, body, _ in self.sent if t == topic]


@pytest.fixture
async def rt(dsn):
    runtime = Runtime(dsn, tick_s=0.05, seed_default=False, sim_default=SimSettings(SimMode.AUTO_ACK, 10),
                      ask_timeout_s=5, min_clearance_s=(0, 0))
    await runtime.start()
    await runtime.create_junction("J", "J", FAST)
    yield runtime
    await runtime.stop()


@pytest.fixture
def mqtt(rt):
    adapter = MqttAdapter(rt, "mqtt://unused", prefix=P)
    adapter._client = FakeClient()            # handler tests: no network
    return adapter


async def settle(adapter):
    while adapter._inflight:
        await asyncio.gather(*list(adapter._inflight))


# ---------------------------------------------------------------- telemetry -------------------
async def test_telemetry_result_and_duplicate_redelivery(mqtt, rt):
    """QoS 1 may deliver twice: the event_id makes the second one a harmless 'duplicate'."""
    e = event()
    mqtt.handle(f"{P}/telemetry", raw(e))
    mqtt.handle(f"{P}/telemetry", raw(e))
    await settle(mqtt)
    results = mqtt._client.on(f"{P}/telemetry/results")
    assert [r["status"] for r in results] == ["accepted", "duplicate"]
    assert results[0]["event_id"] == e["event_id"] and results[0]["queue_sizes"]["NORTH"] == 1
    assert len(rt.actor("J").snapshot.state.queues[D.NORTH]) == 1           # applied once


async def test_invalid_messages_get_the_same_errors_as_rest(mqtt):
    mqtt.handle(f"{P}/telemetry", b"{not json")
    mqtt.handle(f"{P}/telemetry", raw(event(sequence_no=-1, event_id="E-BAD")))
    mqtt.handle(f"{P}/telemetry", raw(event(junction="NOPE", event_id="E-404")))
    mqtt.handle(f"{P}/telemetry", b"x" * (64 * 1024 + 1))
    await settle(mqtt)
    bad_json, bad_seq, unknown, too_big = mqtt._client.on(f"{P}/telemetry/results")
    assert bad_json["error"]["code"] == "VALIDATION_ERROR" and bad_json["status_code"] == 400
    assert bad_json["error"]["details"]["errors"][0]["field"] == "body"
    assert bad_seq["event_id"] == "E-BAD" and bad_seq["error"]["details"]["errors"][0]["field"] == "sequence_no"
    assert unknown == {"event_id": "E-404", "status_code": 404, "error": unknown["error"]}
    assert unknown["error"]["code"] == "JUNCTION_NOT_FOUND"
    assert too_big["error"]["code"] == "PAYLOAD_TOO_LARGE"


async def test_arrival_order_is_kept_for_a_burst(mqtt, rt):
    """Messages are submitted to the mailbox synchronously, so 30 back-to-back events are processed in
    exactly the order they arrived (the audit log is the proof)."""
    sent = [f"V{i:02d}" for i in range(30)]
    for v in sent:
        mqtt.handle(f"{P}/telemetry", raw(event(vehicle=v)))
    await settle(mqtt)
    rows = await rt.audit("J", limit=100, event_type="VEHICLE_ARRIVED")
    assert [r["details"]["vehicle_id"] for r in reversed(rows)] == sent


async def test_a_junction_that_does_not_answer_in_time_gets_503_like_rest(mqtt, rt):
    """Same timeout as REST's ask(): the sender is told JUNCTION_TIMEOUT instead of waiting forever."""
    rt.actor("J")._ask_timeout_s = 0                  # any answer is now "too late"
    mqtt.handle(f"{P}/telemetry", raw(event(event_id="E-SLOW")))
    await settle(mqtt)
    [r] = mqtt._client.on(f"{P}/telemetry/results")
    assert r["event_id"] == "E-SLOW" and r["status_code"] == 503 and r["error"]["code"] == "JUNCTION_TIMEOUT"


async def test_unknown_topic_is_ignored(mqtt):
    mqtt.handle(f"{P}/something/else", raw({"x": 1}))
    await settle(mqtt)
    assert mqtt._client.sent == []


# ---------------------------------------------------------------- controller -----------------
async def wait_for(pred, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "condition never met"
        await asyncio.sleep(0.02)


async def test_controller_ack_and_delayed_ack_over_mqtt(mqtt, rt):
    await wait_for(lambda: rt.view("J")["mode"] == "AUTOMATIC" and rt.view("J")["actual_stage"] == "GREEN")
    # nothing pending -> same 409 code as REST
    mqtt.handle(f"{P}/controller/ack", raw({"junction_id": "J", "result": "ACK"}))
    await settle(mqtt)
    assert mqtt._client.on(f"{P}/controller/results")[-1]["error"]["code"] == "NO_PENDING_COMMAND"

    rt.controller.configure("J", SimMode.MANUAL)                              # we are the PLC
    other = "NORTH" if rt.view("J")["actual_group"] == "EW" else "EAST"
    from app.domain.messages import ManualGreenRequest
    await rt.ask("J", ManualGreenRequest(direction=D(other), operator_id="op"))
    pending = rt.view("J")["pending"]["command_id"]
    mqtt.handle(f"{P}/controller/ack", raw({"junction_id": "J", "result": "ACK", "delay_ms": 50}))
    await settle(mqtt)
    scheduled = mqtt._client.on(f"{P}/controller/results")[-1]
    assert scheduled["status"] == "scheduled" and scheduled["command_id"] == pending
    await wait_for(lambda: rt.view("J")["actual_stage"] == "YELLOW")


# ---------------------------------------------------------------- outbound -------------------
async def test_state_is_published_retained_and_audit_rows_follow(mqtt, rt):
    events = rt.bus.subscribe_all()
    pump = asyncio.create_task(mqtt._pump(events))
    try:
        mqtt.handle(f"{P}/telemetry", raw(event(vehicle="AUD-1")))
        await settle(mqtt)
        await wait_for(lambda: any("AUD-1" in json.dumps(b) for b in mqtt._client.on(f"{P}/junctions/J/audit")))
        states = [(b, retain) for t, b, retain in mqtt._client.sent if t == f"{P}/junctions/J/state"]
        assert states and all(retain for _, retain in states)                 # retained: late joiners see it
        assert states[-1][0]["queue_sizes"]["NORTH"] == 1
    finally:
        pump.cancel()
        rt.bus.unsubscribe_all(events)


async def test_broker_down_never_affects_rest(dsn):
    """No broker listening: MQTT stays 'connecting', the API and health keep working."""
    app = create_app(dsn, tick_s=0.05, seed_default=True, mqtt_url="mqtt://127.0.0.1:1",
                     runtime_options={"sim_default": SimSettings(SimMode.AUTO_ACK, 10), "min_clearance_s": (0, 0)})
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            await asyncio.sleep(0.2)
            health = await c.get("/api/health")
            assert health.status_code == 200 and health.json()["mqtt"] == "connecting"
            r = await c.post("/api/telemetry/events", json=event(junction="A"))
            assert r.status_code == 202


async def test_health_reports_mqtt_disabled_without_url(dsn, monkeypatch):
    monkeypatch.delenv("MQTT_URL", raising=False)
    app = create_app(dsn, tick_s=0.05, runtime_options={"min_clearance_s": (0, 0)})
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
            assert (await c.get("/api/health")).json()["mqtt"] == "disabled"


# ---------------------------------------------------------------- live broker ----------------
def _broker_up() -> bool:
    try:
        socket.create_connection(("localhost", 1883), timeout=0.5).close()
        return True
    except OSError:
        return False


live = pytest.mark.skipif(not _broker_up(), reason="no MQTT broker on localhost:1883 (docker compose up -d mqtt)")


@live
async def test_live_broker_end_to_end(rt):
    """Real broker: publish the same event twice at QoS 1 -> accepted + duplicate; the junction state is
    retained, so a client that subscribes LATER still receives it immediately."""
    prefix = f"itest-{uuid.uuid4().hex[:8]}"
    adapter = MqttAdapter(rt, "mqtt://localhost:1883", prefix=prefix, identifier=f"backend-{prefix}")
    await adapter.start()
    try:
        await wait_for(lambda: adapter.status == "connected", timeout=5)
        async with aiomqtt.Client("localhost", 1883, identifier=f"sensor-{prefix}") as sensor:
            await sensor.subscribe(f"{prefix}/telemetry/results", qos=1)
            e = raw(event(vehicle="LIVE-1"))
            await sensor.publish(f"{prefix}/telemetry", e, qos=1)
            await sensor.publish(f"{prefix}/telemetry", e, qos=1)
            statuses = []
            async with asyncio.timeout(5):
                async for m in sensor.messages:
                    statuses.append(json.loads(m.payload)["status"])
                    if len(statuses) == 2:
                        break
            assert statuses == ["accepted", "duplicate"]

        await wait_for(lambda: rt.view("J")["queue_sizes"]["NORTH"] >= 1)
        await asyncio.sleep(0.2)                       # let the publisher flush the newest state
        async with aiomqtt.Client("localhost", 1883, identifier=f"late-{prefix}") as late:
            await late.subscribe(f"{prefix}/junctions/J/state", qos=1)
            async with asyncio.timeout(5):
                m = await anext(late.messages)
            assert m.retain and json.loads(m.payload)["junction_id"] == "J"
            await late.publish(f"{prefix}/junctions/J/state", b"", retain=True)   # clear the retained test message
    finally:
        await adapter.stop()


@live
async def test_live_an_unexpected_error_on_one_message_does_not_kill_the_link(rt, monkeypatch):
    """A bug while handling one message is logged; the next message is still processed."""
    prefix = f"itest-{uuid.uuid4().hex[:8]}"
    adapter = MqttAdapter(rt, "mqtt://localhost:1883", prefix=prefix, identifier=f"backend-{prefix}")
    real, calls = adapter.handle, []

    def buggy(topic, payload):
        calls.append(topic)
        if len(calls) == 1:
            raise RuntimeError("simulated bug")
        real(topic, payload)
    monkeypatch.setattr(adapter, "handle", buggy)
    await adapter.start()
    try:
        await wait_for(lambda: adapter.status == "connected", timeout=5)
        async with aiomqtt.Client("localhost", 1883, identifier=f"sensor-{prefix}") as sensor:
            await sensor.subscribe(f"{prefix}/telemetry/results", qos=1)
            await sensor.publish(f"{prefix}/telemetry", raw(event(vehicle="BOOM")), qos=1)
            await sensor.publish(f"{prefix}/telemetry", raw(event(vehicle="NEXT")), qos=1)
            async with asyncio.timeout(5):
                m = await anext(sensor.messages)
            assert json.loads(m.payload)["status"] == "accepted" and adapter.status == "connected"
    finally:
        await adapter.stop()
