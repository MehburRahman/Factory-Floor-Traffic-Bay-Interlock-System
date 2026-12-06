"""FastAPI app: wiring + lifespan. Nothing here decides anything — it connects HTTP to the Runtime.

Run:  uvicorn app.main:app --workers 1      (ONE worker: timers + actors live in this process, C18)
Env:  DATABASE_URL  postgresql://app:app@localhost:5432/interlock
      CORS_ORIGINS  comma-separated, default http://localhost:5173 (the Vite dev server)
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi

from app.application.runtime import Runtime

from .api import routes_controller, routes_junctions, routes_stream, routes_telemetry
from .api.errors import CatchAllMiddleware, error_response, install_error_handlers
from .mqtt.adapter import MqttAdapter

DEFAULT_DSN = "postgresql://app:app@localhost:5432/interlock"

DESCRIPTION = """
Safety interlock for factory-floor junctions. Operators and sensors express **intent**
(telemetry, manual green requests); the engine decides, and no endpoint can set a signal colour.

* Every change goes through one mailbox per junction (no races), is checked by `assert_safe`,
  stored with its audit lines in one transaction, and only then sent to the controller.
* Errors always look like `{"error": {"code", "message", "details"}}`.
* Live updates: `GET /api/junctions/{id}/stream` (Server-Sent Events).
"""


def create_app(dsn: str | None = None, *, tick_s: float = 1.0, seed_default: bool = True,
               cors_origins: list[str] | None = None, runtime_options: dict[str, Any] | None = None,
               mqtt_url: str | None = None) -> FastAPI:
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # Boot recovery happens here: load every junction, re-sync each through ALL_RED (section 13).
        runtime = Runtime(dsn or os.environ.get("DATABASE_URL", DEFAULT_DSN), tick_s=tick_s,
                          seed_default=seed_default, **(runtime_options or {}))
        await runtime.start()
        app.state.runtime = runtime
        # Optional MQTT transport (bonus): only when a broker URL is configured.
        url = mqtt_url or os.environ.get("MQTT_URL")
        app.state.mqtt = MqttAdapter(runtime, url, prefix=os.environ.get("MQTT_TOPIC_PREFIX", "interlock")) if url else None
        if app.state.mqtt:
            await app.state.mqtt.start()
        try:
            yield
        finally:
            if app.state.mqtt:              # stop the inbound door before the junction workers
                await app.state.mqtt.stop()
            await runtime.stop()

    app = FastAPI(title="Factory Floor Traffic & Bay Interlock", version="1.0.0",
                  description=DESCRIPTION, lifespan=lifespan)
    origins = cors_origins if cors_origins is not None else [
        o.strip() for o in os.environ.get("CORS_ORIGINS", "http://localhost:5173").split(",") if o.strip()]
    # Order matters: the LAST added middleware is the OUTERMOST. CatchAll must sit inside CORS so
    # even a 500 carries the CORS headers (otherwise the browser hides our error body).
    app.add_middleware(CatchAllMiddleware)
    app.add_middleware(CORSMiddleware, allow_origins=origins, allow_methods=["GET", "POST", "PUT"],
                       allow_headers=["Content-Type"])
    install_error_handlers(app)
    for module in (routes_junctions, routes_telemetry, routes_controller, routes_stream):
        app.include_router(module.router)

    def openapi() -> dict[str, Any]:
        # Validation errors are returned as 400 (uniform error body), so drop FastAPI's automatic 422.
        if app.openapi_schema is None:
            schema = get_openapi(title=app.title, version=app.version, description=app.description,
                                 routes=app.routes)
            for ops in schema["paths"].values():
                for op in ops.values():
                    op.get("responses", {}).pop("422", None)
            app.openapi_schema = schema
        return app.openapi_schema

    app.openapi = openapi

    @app.get("/api/health", tags=["system"], summary="DB reachable and junction workers running")
    async def health() -> Any:
        try:
            info = await app.state.runtime.health()
        except Exception as e:                       # DB down / timeout
            return error_response(503, "DB_UNAVAILABLE", "Database is not reachable.", {"reason": repr(e)})
        # MQTT is an optional extra door: its state is reported, but a broker outage is not a 503.
        info["mqtt"] = app.state.mqtt.status if app.state.mqtt else "disabled"
        if info["dead_actors"]:
            return error_response(503, "ACTOR_DOWN", "A junction worker is not running.", info)
        return {"status": "ok", **info}

    return app


app = create_app()
