"""Server-Sent Events (SSE) broadcast hub for active browser sessions."""

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from typing import Any

from lookout.adapters.web.serialization import serialize_event
from lookout.domain.models import CameraEvent

logger = logging.getLogger(__name__)

#: Optional per-subscriber predicate evaluated against the serialized payload.
SubscriberPredicate = Callable[[dict[str, Any]], bool]


class SSEBroadcastHub:
    """In-memory pub/sub hub for Server-Sent Events dispatch to connected clients."""

    def __init__(self) -> None:
        self._subscribers: dict[asyncio.Queue[str], SubscriberPredicate | None] = {}
        self._lock = asyncio.Lock()

    async def subscribe(self, predicate: SubscriberPredicate | None = None) -> asyncio.Queue[str]:
        """Register a new SSE client subscriber queue with an optional predicate."""
        queue: asyncio.Queue[str] = asyncio.Queue()
        async with self._lock:
            self._subscribers[queue] = predicate
        return queue

    async def unsubscribe(self, queue: asyncio.Queue[str]) -> None:
        """Unregister an SSE client subscriber queue."""
        async with self._lock:
            self._subscribers.pop(queue, None)

    async def broadcast(self, message: str) -> None:
        """Broadcast raw message string to all active subscribers."""
        async with self._lock:
            for queue in list(self._subscribers):
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(message)

    async def broadcast_event(self, event: CameraEvent | dict[str, Any]) -> None:
        """Broadcast a domain event to subscribers whose predicate matches it.

        A predicate exception is treated as non-matching and logged so one
        malformed payload can never break fan-out for the other subscribers.
        """
        data = serialize_event(event) if isinstance(event, CameraEvent) else event
        payload = json.dumps(data)
        message = f"event: camera_event\ndata: {payload}\n\n"
        async with self._lock:
            for queue, predicate in list(self._subscribers.items()):
                if predicate is not None:
                    try:
                        if not predicate(data):
                            continue
                    except Exception:
                        logger.exception("SSE subscriber predicate failed; dropping event")
                        continue
                with contextlib.suppress(asyncio.QueueFull):
                    queue.put_nowait(message)
