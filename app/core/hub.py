"""Realtime JSON fan-out to connected WebSockets.

One socket per browser tab carries everything that is not media: presence,
chat, viewer list, signaling answers and trickled ICE candidates.

Sends are serialised per connection with an ``asyncio.Lock`` because two
coroutines (a chat broadcast and an ICE candidate) can fire at the same instant
and interleaving frames on one socket corrupts the stream.
"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from fastapi import WebSocket

from app.logging_conf import get_logger

log = get_logger(__name__)


class _Connection:
    __slots__ = ("ws", "lock")

    def __init__(self, ws: WebSocket) -> None:
        self.ws = ws
        self.lock = asyncio.Lock()


class RealtimeHub:
    def __init__(self) -> None:
        self._connections: dict[str, set[_Connection]] = defaultdict(set)
        self._lock = asyncio.Lock()

    async def register(self, user_id: str, ws: WebSocket) -> _Connection:
        conn = _Connection(ws)
        async with self._lock:
            self._connections[user_id].add(conn)
        return conn

    async def unregister(self, user_id: str, conn: _Connection) -> None:
        async with self._lock:
            bucket = self._connections.get(user_id)
            if bucket is None:
                return
            bucket.discard(conn)
            if not bucket:
                self._connections.pop(user_id, None)

    async def send_to(self, user_id: str, payload: dict[str, Any]) -> bool:
        """Deliver to every tab of one user. Returns False if they are offline."""
        async with self._lock:
            conns = tuple(self._connections.get(user_id, ()))
        if not conns:
            return False

        delivered = False
        for conn in conns:
            try:
                async with conn.lock:
                    await conn.ws.send_json(payload)
                delivered = True
            except Exception:  # socket died mid-send: drop it, do not raise
                await self.unregister(user_id, conn)
        return delivered

    async def broadcast(self, payload: dict[str, Any], *, exclude: str | None = None) -> int:
        async with self._lock:
            targets = tuple(self._connections.keys())

        count = 0
        for user_id in targets:
            if user_id == exclude:
                continue
            if await self.send_to(user_id, payload):
                count += 1
        return count

    def is_connected(self, user_id: str) -> bool:
        return bool(self._connections.get(user_id))

    @property
    def connection_count(self) -> int:
        return sum(len(bucket) for bucket in self._connections.values())

    async def close_all(self) -> None:
        async with self._lock:
            buckets = list(self._connections.values())
            self._connections.clear()
        for bucket in buckets:
            for conn in bucket:
                try:
                    await conn.ws.close()
                except Exception:
                    pass
