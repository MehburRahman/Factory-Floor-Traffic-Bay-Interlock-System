"""Every error, from every layer, leaves the API in ONE shape (plan section 14):

    {"error": {"code": "TRANSITION_IN_PROGRESS", "message": "...", "details": {...}}}

The domain raises DomainError subclasses and never knows about HTTP; this file is the only
place that decides the status code.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.application.errors import NotFound, Unavailable
from app.domain.errors import CommandRejected, DomainError, InvalidInput

log = logging.getLogger(__name__)

STATUS_BY_ERROR: tuple[tuple[type[DomainError], int], ...] = (
    (InvalidInput, 400),
    (NotFound, 404),
    (CommandRejected, 409),
    (Unavailable, 503),
)


def error_response(status: int, code: str, message: str, details: dict[str, Any] | None = None,
                   headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message, "details": details or {}}},
                        status_code=status, headers=headers)


def status_for(exc: DomainError) -> int:
    """The HTTP-equivalent status of a domain/application error (also reported over MQTT)."""
    return next((s for cls, s in STATUS_BY_ERROR if isinstance(exc, cls)), 500)


async def _domain_error(_: Request, exc: DomainError) -> JSONResponse:
    status = status_for(exc)
    # 503 = temporary: tell well-behaved clients when to retry (with the same idempotency key)
    headers = {"Retry-After": "1"} if status == 503 else None
    return error_response(status, exc.code, exc.message, exc.details, headers)


def _field_error(e: dict[str, Any]) -> dict[str, str]:
    if e["type"] == "json_invalid":      # REST loc is ("body", <char position>): not a field name
        where = f" at character {e['loc'][-1]}" if e["loc"] else ""   # MQTT (model_validate_json): loc = ()
        return {"field": "body", "problem": f"invalid JSON{where}"}
    return {"field": ".".join(str(p) for p in e["loc"] if p != "body"), "problem": e["msg"]}


def validation_error_body(errors: list[dict[str, Any]]) -> dict[str, Any]:
    """{"code": "VALIDATION_ERROR", ...} for pydantic errors: one shape for REST and MQTT."""
    fields = [_field_error(e) for e in errors]
    first = fields[0] if fields else {"field": "", "problem": "invalid request"}
    return {"code": "VALIDATION_ERROR", "message": f"{first['field'] or 'body'}: {first['problem']}",
            "details": {"errors": fields}}


async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
    # 400 instead of FastAPI's default 422, so the body has the same shape as every other error.
    b = validation_error_body(list(exc.errors()))
    return error_response(400, b["code"], b["message"], b["details"])


async def _http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
    codes = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED"}
    return error_response(exc.status_code, codes.get(exc.status_code, "HTTP_ERROR"), str(exc.detail))


async def _unexpected(_: Request, exc: Exception) -> JSONResponse:
    # Never leak internals (stack traces, SQL) to the client; the log has everything.
    log.exception("unhandled error")
    return error_response(500, "INTERNAL_ERROR", "Unexpected server error. It has been logged.")


class CatchAllMiddleware:
    """Turns an unexpected exception into the uniform 500 body INSIDE the CORS middleware.

    Starlette's own handler for `Exception` runs in its outermost middleware, i.e. outside CORS, so a
    500 had no Access-Control-Allow-Origin header and the browser reported a bare "CORS error"
    instead of our error body. Plain ASGI (not BaseHTTPMiddleware) so SSE streaming is untouched.
    """

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, receive, tracking_send)
        except Exception:
            if started:          # headers already sent (e.g. mid-stream): nothing sensible to answer
                raise
            log.exception("unhandled error")
            await error_response(500, "INTERNAL_ERROR", "Unexpected server error. It has been logged.")(
                scope, receive, send)


def install_error_handlers(app: FastAPI) -> None:
    app.add_exception_handler(DomainError, _domain_error)
    app.add_exception_handler(RequestValidationError, _validation_error)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(Exception, _unexpected)
