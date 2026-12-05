"""Lightweight thread-safe Server-Sent Events (SSE) bus for offline realtime updates."""

from __future__ import annotations

import json
import queue
import threading
from typing import Any


class EventBus:
    """Broadcasts JSON events to connected UI clients using pure stdlib."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[str]] = set()

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=64)
        with self._lock:
            self._subscribers.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subscribers.discard(q)

    def publish(self, event_type: str, payload: dict[str, Any] | None = None) -> None:
        message = f"event: {event_type}\ndata: {json.dumps(payload or {})}\n\n"
        with self._lock:
            subs = list(self._subscribers)
        for q in subs:
            if q.full():
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
            try:
                q.put_nowait(message)
            except queue.Full:
                pass


event_bus = EventBus()
