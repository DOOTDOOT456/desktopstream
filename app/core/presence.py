"""Presence tracking.

Multi-tab aware: a user is online while at least one socket is registered, so
closing one tab does not flip the indicator for their friends. Presence changes
are pushed to friends only - never broadcast to everyone - which keeps the
disclosure surface small.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

from app.logging_conf import get_logger

if TYPE_CHECKING:  # pragma: no cover
    from app.core.hub import RealtimeHub
    from app.services.friends import FriendService

log = get_logger(__name__)


class PresenceManager:
    def __init__(self, hub: RealtimeHub, friends: FriendService) -> None:
        self._hub = hub
        self._friends = friends
        self._online: dict[str, int] = {}  # user_id -> open socket count
        self._last_seen: dict[str, float] = {}

    # -- transitions ----------------------------------------------------------
    async def connect(self, user_id: str) -> None:
        count = self._online.get(user_id, 0)
        self._online[user_id] = count + 1
        if count:  # already online in another tab: nothing to announce
            return
        self._last_seen[user_id] = time.time()
        await self._notify_friends(user_id, online=True)

    async def disconnect(self, user_id: str) -> None:
        count = self._online.get(user_id, 0) - 1
        if count > 0:
            self._online[user_id] = count
            return
        self._online.pop(user_id, None)
        self._last_seen[user_id] = time.time()
        await self._notify_friends(user_id, online=False)

    async def _notify_friends(self, user_id: str, *, online: bool) -> None:
        payload = {
            "type": "presence",
            "user_id": user_id,
            "online": online,
            "at": time.time(),
        }
        for friend_id in await self._friends.friend_ids(user_id):
            await self._hub.send_to(friend_id, payload)

    # -- queries --------------------------------------------------------------
    def is_online(self, user_id: str) -> bool:
        return user_id in self._online

    def online_users(self) -> set[str]:
        return set(self._online)

    def last_seen(self, user_id: str) -> float | None:
        return self._last_seen.get(user_id)

    def snapshot(self) -> dict[str, bool]:
        """``{user_id: online}`` for every user we have ever seen."""
        ids = set(self._online) | set(self._last_seen)
        return {uid: uid in self._online for uid in ids}
