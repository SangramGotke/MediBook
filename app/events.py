"""Lightweight in-memory Server-Sent Events (SSE) bus for offline realtime updates."""

from __future__ import annotations

import asyncio
import json
from typing import Any


class EventBus:
    """Broadcasts JSON events to connected UI clients without external brokers."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[str]] = set()
        self._loop: asyncio.AbstractEventLoop | None = None

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[str]:
        queue: asyncio.Queue[str] = asyncio.Queue(maxsize=64)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        self._subscribers.discard(queue)

    def publish(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        message = f"event: {event_type}\ndata: {json.dumps(payload or {})}\n\n"
        dead: list[asyncio.Queue[str]] = []
        for q in list(self._subscribers):
            try:
                if self._loop and self._loop.is_running():
                    self._loop.call_soon_threadsafe(self._put_nowait, q, message)
                else:
                    self._put_nowait(q, message)
            except Exception:
                dead.append(q)
        for q in dead:
            self._subscribers.discard(q)

    @staticmethod
    def _put_nowait(queue: asyncio.Queue[str], message: str) -> None:
        if queue.full():
            try:
                queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            queue.put_nowait(message)
        except asyncio.QueueFull:
            pass


event_bus = EventBus()
