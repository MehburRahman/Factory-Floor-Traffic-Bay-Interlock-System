"""One actor per junction: a mailbox (asyncio.Queue) + ONE worker task.

Every message for a junction (HTTP command, telemetry, controller reply, timer, tick, recovery)
goes through its mailbox, so they are processed strictly one at a time. That is the whole
concurrency story: no locks, no lost updates, no two transitions started by racing requests
(plan test 13), while different junctions still run in parallel.

  ask(msg)   await the result (HTTP handlers): raises the DomainError / Unavailable
  tell(msg)  fire-and-forget, SYNCHRONOUS (timers / simulated controller call it from call_later)
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import asyncpg

from app.domain.errors import DomainError
from app.domain.messages import Message, Tick
from app.infrastructure.repositories import Snapshot

from .errors import Unavailable

log = logging.getLogger(__name__)

Process = Callable[[Snapshot, Message], Awaitable[tuple[Snapshot, dict[str, Any]]]]

# Failures that are about the outside world (DB down, network), not about the message itself.
INFRA_ERRORS = (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, asyncio.TimeoutError)
RETRY_MAX_DELAY_S = 5.0
_STOP = object()


class JunctionActor:
    def __init__(self, snapshot: Snapshot, process: Process, *, ask_timeout_s: float = 10.0):
        self._snapshot = snapshot
        self._process = process
        self._ask_timeout_s = ask_timeout_s
        self._mailbox: asyncio.Queue = asyncio.Queue()
        self._tick_queued = False
        self._stopped = False
        self._task = asyncio.create_task(self._run(), name=f"junction-{self.junction_id}")

    @property
    def junction_id(self) -> str:
        return self._snapshot.state.junction_id

    @property
    def alive(self) -> bool:
        return not self._task.done()

    @property
    def snapshot(self) -> Snapshot:
        """Last COMMITTED state. Safe to read any time (it is replaced, never mutated)."""
        return self._snapshot

    # ------------------------------------------------------------------------------------------
    def tell(self, msg: Message, _attempt: int = 0) -> None:
        if self._stopped:
            return
        if isinstance(msg, Tick):
            if self._tick_queued:       # a slow DB must not pile up thousands of ticks: one is enough
                return
            self._tick_queued = True
        self._mailbox.put_nowait((msg, None, _attempt))

    def submit(self, msg: Message) -> asyncio.Future:
        """Enqueue NOW (synchronously) and return the future of the result. Callers that must keep
        the arrival order of a stream (the MQTT adapter) submit in order and await later."""
        if self._stopped:
            raise Unavailable("SHUTTING_DOWN", "The service is shutting down.")
        fut = asyncio.get_running_loop().create_future()
        self._mailbox.put_nowait((msg, fut, 0))
        return fut

    async def ask(self, msg: Message) -> dict[str, Any]:
        return await self.result(self.submit(msg))

    async def result(self, fut: asyncio.Future) -> dict[str, Any]:
        """Wait for a submitted message's result with the same timeout for every transport."""
        try:
            return await asyncio.wait_for(fut, self._ask_timeout_s)
        except TimeoutError:
            raise Unavailable("JUNCTION_TIMEOUT",
                              "Junction did not answer in time; the command may still be applied. "
                              "Retrying with the same event_id/request_id is safe.") from None

    async def stop(self) -> None:
        self._stopped = True
        self._mailbox.put_nowait((_STOP, None, 0))
        await self._task

    def cancel(self) -> None:
        """Last resort for shutdown only (stop() timed out)."""
        self._stopped = True
        self._task.cancel()

    # ------------------------------------------------------------------------------------------
    async def _run(self) -> None:
        while True:
            msg, fut, attempt = await self._mailbox.get()
            if msg is _STOP:
                return
            if isinstance(msg, Tick):
                self._tick_queued = False
            try:
                self._snapshot, result = await self._process(self._snapshot, msg)
            except Unavailable as e:                 # e.g. CONCURRENT_UPDATE: temporary, like a DB error
                log.warning("junction %s: %s unavailable (%s)", self.junction_id, type(msg).__name__, e.code)
                self._fail_or_redeliver(msg, fut, attempt, e)
            except DomainError as e:
                _settle(fut, exc=e)
            except asyncpg.DataError as e:
                # The DB refused the DATA (a value it cannot store): retrying can never succeed and it
                # is not an outage. It means validation missed something -> treat as a bug, below.
                log.exception("junction %s: database rejected data of %s", self.junction_id, type(msg).__name__)
                _settle(fut, exc=e)
            except INFRA_ERRORS as e:
                log.error("junction %s: %s failed (%r)", self.junction_id, type(msg).__name__, e)
                self._fail_or_redeliver(msg, fut, attempt,
                                        Unavailable("STORAGE_UNAVAILABLE", "Database unavailable, try again."))
            except Exception as e:     # a bug: log it, answer the caller, but NEVER let the worker die
                log.exception("junction %s: unexpected error on %s", self.junction_id, type(msg).__name__)
                _settle(fut, exc=e)
            else:
                _settle(fut, result=result)

    def _fail_or_redeliver(self, msg: Message, fut: asyncio.Future | None, attempt: int, err: Unavailable) -> None:
        if fut is not None:
            _settle(fut, exc=err)                    # a caller is waiting: it decides whether to retry
        elif not isinstance(msg, Tick):              # the next tick comes anyway
            # Nobody waits for a timer / controller reply, and losing one would stall the junction
            # (the tick watchdog is only the backstop). Re-deliver later; the engine's guards make a
            # late or repeated message harmless.
            delay = min(RETRY_MAX_DELAY_S, 0.25 * 2 ** attempt)
            asyncio.get_running_loop().call_later(delay, self.tell, msg, attempt + 1)


def _settle(fut: asyncio.Future | None, *, result: Any = None, exc: BaseException | None = None) -> None:
    if fut is None or fut.done():        # done = the caller timed out and went away
        return
    if exc is not None:
        fut.set_exception(exc)
    else:
        fut.set_result(result)
