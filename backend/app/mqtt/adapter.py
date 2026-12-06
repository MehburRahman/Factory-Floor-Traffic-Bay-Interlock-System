"""MQTT transport (the brief's optional bonus): a second door into the SAME application layer.

Sensors and PLCs often speak MQTT rather than HTTP. This adapter accepts exactly the messages the REST
API accepts, validated by the same schemas, processed by the same junction actor, transaction and
safety checks. It never touches state itself.

Topics (prefix default "interlock"):
  IN   <p>/telemetry                  QoS 1  body = POST /api/telemetry/events
  IN   <p>/controller/ack             QoS 1  body = POST /api/controller/ack (incl. delay_ms)
  OUT  <p>/telemetry/results          QoS 1  {"event_id", "status", "queue_sizes"}
                                             or {"event_id", "status_code", "error"}
  OUT  <p>/controller/results         QoS 1  {"junction_id", "result", "status", ...}
                                             or {"junction_id", "result", "status_code", "error"}
  OUT  <p>/junctions/<id>/state       QoS 1  RETAINED full junction view: a new subscriber gets it at once
  OUT  <p>/junctions/<id>/audit       QoS 1  every audit row, as written

Delivery: QoS 1 is "at least once", so the broker may deliver a message twice. Telemetry carries an
event_id and is de-duplicated in the database, so a redelivery is answered "duplicate" and changes
nothing: at-least-once delivery + idempotent processing = exactly-once effect.

Ordering: messages are SUBMITTED to the junction mailbox synchronously, in arrival order, and only
awaited afterwards, so the adapter keeps a sensor's order without one slow junction blocking others.

Failure: the adapter reconnects with backoff (1s .. 10s). A broker outage never affects the REST API;
/api/health reports the MQTT link as "disabled", "connecting" or "connected". A result that takes
longer than the junction's timeout is answered 503 JUNCTION_TIMEOUT, as in REST. An unexpected error
on one message is logged and the link carries on.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any
from urllib.parse import urlparse

import aiomqtt
from pydantic import ValidationError

from app.api.errors import status_for, validation_error_body
from app.api.schemas import ControllerReplyIn, TelemetryIn
from app.application.controller_replies import controller_reply
from app.application.runtime import Runtime
from app.domain.errors import DomainError
from app.domain.messages import Telemetry

log = logging.getLogger(__name__)

MAX_PAYLOAD_BYTES = 64 * 1024     # a sensor event is < 1 KB; refuse anything absurd before parsing it
RECONNECT_MAX_S = 10.0


class MqttAdapter:
    def __init__(self, rt: Runtime, url: str, *, prefix: str = "interlock",
                 identifier: str = "interlock-backend"):
        u = urlparse(url)
        self._host, self._port = u.hostname or "localhost", u.port or 1883
        self._rt, self._prefix, self._identifier = rt, prefix.rstrip("/"), identifier
        self._client: Any = None          # aiomqtt.Client while connected (tests put a fake here)
        self._task: asyncio.Task | None = None
        self._inflight: set[asyncio.Task] = set()
        self.status = "connecting"

    # ---------------------------------------------------------------- lifecycle ---------------
    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="mqtt")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        for t in list(self._inflight):
            t.cancel()

    async def _run(self) -> None:
        delay = 1.0
        while True:
            pump: asyncio.Task | None = None
            events = self._rt.bus.subscribe_all()
            try:
                # Persistent session (clean_session=False): QoS 1 messages sent while we were away are
                # delivered when we come back; duplicates are harmless (see module docstring).
                async with aiomqtt.Client(self._host, self._port, identifier=self._identifier,
                                          clean_session=False) as client:
                    self._client, self.status, delay = client, "connected", 1.0
                    log.info("MQTT connected to %s:%s", self._host, self._port)
                    await client.subscribe(f"{self._prefix}/telemetry", qos=1)
                    await client.subscribe(f"{self._prefix}/controller/ack", qos=1)
                    await self._publish_all_states()
                    pump = asyncio.create_task(self._pump(events), name="mqtt-publisher")
                    async for message in client.messages:
                        try:
                            self.handle(str(message.topic), bytes(message.payload or b""))
                        except Exception:       # a bug on ONE message must not end the link
                            log.exception("MQTT message on %s could not be handled", message.topic)
            except aiomqtt.MqttError as e:
                log.warning("MQTT link down (%s); retrying in %.0fs", e, delay)
            except Exception:                   # unexpected: log it and reconnect, never die silently
                log.exception("MQTT adapter error; retrying in %.0fs", delay)
            finally:
                self._client, self.status = None, "connecting"
                self._rt.bus.unsubscribe_all(events)
                if pump:
                    pump.cancel()
            await asyncio.sleep(delay)          # background task, not a request handler
            delay = min(delay * 2, RECONNECT_MAX_S)

    # ---------------------------------------------------------------- inbound -----------------
    def handle(self, topic: str, payload: bytes) -> None:
        """SYNCHRONOUS on purpose: the message is in the junction's mailbox before the next one is read."""
        if topic == f"{self._prefix}/telemetry":
            self._telemetry(payload)
        elif topic == f"{self._prefix}/controller/ack":
            self._controller(payload)
        else:
            log.debug("MQTT: ignoring topic %s", topic)

    def _telemetry(self, payload: bytes) -> None:
        results = f"{self._prefix}/telemetry/results"
        body = self._parse(payload, TelemetryIn, results, "event_id")
        if body is None:
            return
        ref = {"event_id": body.event_id}
        msg = Telemetry(body.event_id, body.event_type, body.direction, body.vehicle_id, body.vehicle_type,
                        body.sequence_no, body.timestamp)
        try:
            result = self._rt.submit(body.junction_id, msg)       # enqueued in order, now
        except DomainError as e:                                  # unknown junction, shutting down
            return self._spawn(self._send(results, {**ref, **_error(e)}))

        async def finish() -> None:
            try:
                out = await result                                # same timeout as REST
                sizes = self._rt.actor(body.junction_id).snapshot.state.queue_sizes()
                await self._send(results, {**ref, "status": out["status"],
                                           "queue_sizes": {str(d): n for d, n in sizes.items()}})
            except DomainError as e:
                await self._send(results, {**ref, **_error(e)})
            except Exception:                                     # a bug: log it, answer like REST's 500
                log.exception("MQTT telemetry %s failed", body.event_id)
                await self._send(results, {**ref, **_INTERNAL})
        self._spawn(finish())

    def _controller(self, payload: bytes) -> None:
        results = f"{self._prefix}/controller/results"
        body = self._parse(payload, ControllerReplyIn, results, "junction_id")
        if body is None:
            return
        ref = {"junction_id": body.junction_id, "result": body.result}

        async def run() -> None:
            try:
                out = await controller_reply(self._rt, body.junction_id, body.result, body.command_id,
                                             body.reason, body.delay_ms)
                await self._send(results, {**ref, **out})
            except DomainError as e:
                await self._send(results, {**ref, **_error(e)})
            except Exception:
                log.exception("MQTT controller reply for %s failed", body.junction_id)
                await self._send(results, {**ref, **_INTERNAL})
        self._spawn(run())

    def _parse(self, payload: bytes, model: Any, results: str, ref_key: str) -> Any:
        """Same validation as REST; an invalid message gets a VALIDATION_ERROR result instead."""
        if len(payload) > MAX_PAYLOAD_BYTES:
            err = {"code": "PAYLOAD_TOO_LARGE", "message": f"Payload over {MAX_PAYLOAD_BYTES} bytes.", "details": {}}
            self._spawn(self._send(results, {"status_code": 400, "error": err}))
            return None
        try:
            return model.model_validate_json(payload)
        except ValidationError as e:
            ref = _best_effort_ref(payload, ref_key)
            self._spawn(self._send(results, {**ref, "status_code": 400,
                                             "error": validation_error_body(list(e.errors()))}))
            return None

    # ---------------------------------------------------------------- outbound ----------------
    async def _pump(self, events: asyncio.Queue) -> None:
        while True:
            junction_id, event = await events.get()
            try:
                if event["type"] == "state":
                    await self._send(self._state_topic(junction_id), event["state"], retain=True)
                elif event["type"] == "audit":
                    await self._send(f"{self._prefix}/junctions/{junction_id}/audit", event["entry"])
                elif event["type"] == "resync":                 # we fell behind: re-send every state
                    await self._publish_all_states()
            except aiomqtt.MqttError:
                log.warning("MQTT publish failed; the reconnect will re-send all states")

    async def _publish_all_states(self) -> None:
        for view in self._rt.views():
            await self._send(self._state_topic(view["junction_id"]), view, retain=True)

    def _state_topic(self, junction_id: str) -> str:
        return f"{self._prefix}/junctions/{junction_id}/state"

    async def _send(self, topic: str, obj: Any, *, retain: bool = False) -> None:
        client = self._client
        if client is None:
            log.debug("MQTT not connected; dropping publish to %s", topic)
            return
        await client.publish(topic, json.dumps(obj, default=str), qos=1, retain=retain)

    def _spawn(self, coro: Any) -> None:
        t = asyncio.create_task(coro)
        self._inflight.add(t)
        t.add_done_callback(self._inflight.discard)


_INTERNAL = {"status_code": 500, "error": {"code": "INTERNAL_ERROR", "message": "Unexpected server error.",
                                           "details": {}}}


def _error(e: DomainError) -> dict[str, Any]:
    return {"status_code": status_for(e), "error": {"code": e.code, "message": e.message, "details": e.details}}


def _best_effort_ref(payload: bytes, key: str) -> dict[str, Any]:
    """Echo the event_id / junction_id of an invalid message if it can be read, so senders can match."""
    try:
        value = json.loads(payload).get(key)
        return {key: value} if isinstance(value, str) and len(value) <= 128 else {}
    except (ValueError, AttributeError):
        return {}
