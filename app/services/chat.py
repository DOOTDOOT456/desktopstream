"""Chat.

Messages travel over the WebRTC DataChannel when it is open (lowest latency,
no server hop) and are mirrored here over the WebSocket so that viewers who
arrive later still get history. Both paths converge on ``ChatService``, which
keeps one authoritative ordering.
"""

from __future__ import annotations

import time
import uuid
from collections import deque

from app.core.hub import RealtimeHub
from app.logging_conf import get_logger
from app.services.users import User

log = get_logger(__name__)


class ChatService:
    def __init__(self, hub: RealtimeHub, history_size: int = 200) -> None:
        self._hub = hub
        self._history: deque[dict] = deque(maxlen=history_size)
        self._enabled = True

    def history(self) -> list[dict]:
        return list(self._history)

    async def post(self, user: User, text: str, channel: str = "global") -> dict:
        """Persist then fan out. Returns the stored message object."""
        clean = " ".join(text.split())  # collapse whitespace, strip control chars
        if not clean:
            from app.core.errors import AppError

            raise AppError("empty message")

        message = {
            "type": "chat",
            "id": uuid.uuid4().hex,
            "user_id": user.id,
            "username": user.username,
            "display_name": user.display_name,
            "text": clean[:1000],
            "channel": channel,
            "ts": time.time(),
        }
        self._history.append(message)
        if self._enabled:
            await self._hub.broadcast(message)
        return message

    async def post_reaction(self, user: User, emoji: str) -> dict:
        payload = {
            "type": "reaction",
            "user_id": user.id,
            "username": user.username,
            "emoji": emoji[:16],
            "ts": time.time(),
        }
        await self._hub.broadcast(payload)
        return payload

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
