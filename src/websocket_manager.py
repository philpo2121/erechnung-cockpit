"""WebSocket connection manager for live job updates.

Owns the set of subscribed clients and provides:

* ``subscribe`` / ``unsubscribe`` — for the FastAPI ``/ws/jobs`` endpoint
* ``broadcast`` — async method, sends JSON payload to all subscribers
* ``broadcast_threadsafe`` — sync entry-point used from worker threads
  (the pipeline runs in ``asyncio.to_thread`` and must hand events back
  to the running event loop)
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from decimal import Decimal
from typing import Any

import structlog
from fastapi import WebSocket
from starlette.websockets import WebSocketState

logger = structlog.get_logger(__name__)


def _default_serializer(obj: Any) -> Any:
    """JSON encoder fallback for Decimal / datetime / Enum values."""
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


class WebSocketManager:
    """Tracks active WebSocket subscribers and fans out events to them."""

    def __init__(self) -> None:
        self._subscribers: set[WebSocket] = set()
        self._lock = asyncio.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Remember the running loop so worker threads can schedule sends."""
        self._loop = loop

    async def subscribe(self, ws: WebSocket) -> None:
        async with self._lock:
            self._subscribers.add(ws)
        logger.debug("ws_subscribe", count=len(self._subscribers))

    async def unsubscribe(self, ws: WebSocket) -> None:
        async with self._lock:
            self._subscribers.discard(ws)
        logger.debug("ws_unsubscribe", count=len(self._subscribers))

    def client_count(self) -> int:
        """Best-effort snapshot of subscriber count (no async lock)."""
        return len(self._subscribers)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        async with self._lock:
            targets = list(self._subscribers)
        if not targets:
            return
        encoded = json.dumps(payload, default=_default_serializer)
        results = await asyncio.gather(
            *(self._safe_send(ws, encoded) for ws in targets),
            return_exceptions=True,
        )
        # Drop dead sockets.
        for ws, result in zip(targets, results, strict=True):
            if isinstance(result, BaseException):
                await self.unsubscribe(ws)

    def broadcast_threadsafe(self, payload: dict[str, Any]) -> None:
        """Entry point for worker threads (pipeline runs sync via to_thread)."""
        if self._loop is None or self._loop.is_closed():
            logger.debug("ws_broadcast_no_loop")
            return
        try:
            asyncio.run_coroutine_threadsafe(self.broadcast(payload), self._loop)
        except RuntimeError as exc:
            logger.debug("ws_broadcast_failed", error=str(exc))

    @staticmethod
    async def _safe_send(ws: WebSocket, encoded: str) -> None:
        if ws.application_state != WebSocketState.CONNECTED:
            raise RuntimeError("websocket disconnected")
        await ws.send_text(encoded)


__all__ = ["WebSocketManager"]
