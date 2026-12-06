"""In-process pub/sub for the SSE stream: junction_id -> set of subscriber queues.

Each subscriber gets a BOUNDED queue. A browser tab that stops reading must not make the server's
memory grow forever: when its queue is full we drop its backlog and send one {"type": "resync"} —
the stream endpoint then sends a fresh full snapshot, so the client is correct again.
"""
from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any


class EventBus:
    def __init__(self, maxsize: int = 256):
        self._maxsize = maxsize
        self._subs: dict[str, set[asyncio.Queue]] = defaultdict(set)
        self._all: set[asyncio.Queue] = set()      # every junction, incl. ones created later (MQTT)

    def subscribe(self, junction_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=self._maxsize)
        self._subs[junction_id].add(q)
        return q

    def unsubscribe(self, junction_id: str, q: asyncio.Queue) -> None:
        subs = self._subs.get(junction_id)
        if subs is not None:
            subs.discard(q)
            if not subs:
                del self._subs[junction_id]

    def subscribe_all(self) -> asyncio.Queue:
        """Queue of (junction_id, event) for EVERY junction. Same overflow rule: on overflow the
        backlog is dropped and one (None, {"type": "resync"}) tells the reader to re-send snapshots."""
        q: asyncio.Queue = asyncio.Queue(maxsize=self._maxsize)
        self._all.add(q)
        return q

    def unsubscribe_all(self, q: asyncio.Queue) -> None:
        self._all.discard(q)

    def subscriber_count(self, junction_id: str) -> int:
        return len(self._subs.get(junction_id, ())) + len(self._all)

    def publish(self, junction_id: str, event: dict[str, Any]) -> None:
        for q in list(self._subs.get(junction_id, ())):
            _offer(q, event, {"type": "resync"})
        for q in list(self._all):
            _offer(q, (junction_id, event), (None, {"type": "resync"}))


def _offer(q: asyncio.Queue, item: Any, resync: Any) -> None:
    try:
        q.put_nowait(item)
    except asyncio.QueueFull:
        while not q.empty():
            q.get_nowait()
        q.put_nowait(resync)
