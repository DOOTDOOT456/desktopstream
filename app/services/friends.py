"""Friend graph.

Edges are symmetric and stored in both directions. The graph is also the
authorization source for viewing: with ``viewer_policy: friends`` only the
broadcaster's friends may pull media, which keeps a leaked link from becoming a
public stream.
"""

from __future__ import annotations

import asyncio

from app.core.errors import NotFound
from app.core.presence import PresenceManager
from app.services.users import UserStore


class FriendService:
    def __init__(self, users: UserStore) -> None:
        self._users = users
        self._edges: dict[str, set[str]] = {}
        self._lock = asyncio.Lock()
        self._seed_defaults()

    def _seed_defaults(self) -> None:
        """Every seeded account is friends with every other one.

        This exists so a fresh install can demo the friends list and presence
        dots immediately. Replace with a real invite/accept flow in production.
        """
        ids = [user.id for user in self._users.all()]
        for left in ids:
            for right in ids:
                if left != right:
                    self._edges.setdefault(left, set()).add(right)

    # -- mutations ------------------------------------------------------------
    async def add_friend(self, user_id: str, friend_id: str) -> None:
        if user_id == friend_id:
            raise NotFound("cannot add yourself")
        if self._users.get(friend_id) is None:
            raise NotFound("no such user")
        async with self._lock:
            self._edges.setdefault(user_id, set()).add(friend_id)
            self._edges.setdefault(friend_id, set()).add(user_id)

    async def remove_friend(self, user_id: str, friend_id: str) -> None:
        async with self._lock:
            self._edges.get(user_id, set()).discard(friend_id)
            self._edges.get(friend_id, set()).discard(user_id)

    # -- queries --------------------------------------------------------------
    async def friend_ids(self, user_id: str) -> set[str]:
        # No lock: set copies are atomic enough for this read-only path and
        # avoids serialising every presence notification behind a lock.
        return set(self._edges.get(user_id, ()))

    async def are_friends(self, user_id: str, other_id: str) -> bool:
        return other_id in self._edges.get(user_id, ())

    async def can_view(self, viewer_id: str, owner_id: str, *, policy: str) -> bool:
        """Viewer permission check used by the signaling path."""
        if viewer_id == owner_id:
            return True
        if policy == "authenticated":
            return True
        return await self.are_friends(viewer_id, owner_id)

    async def list_friends(self, user_id: str, presence: PresenceManager) -> list[dict]:
        result: list[dict] = []
        for friend_id in sorted(await self.friend_ids(user_id)):
            user = self._users.get(friend_id)
            if user is None:
                continue
            result.append(
                {
                    "id": user.id,
                    "username": user.username,
                    "display_name": user.display_name,
                    "online": presence.is_online(friend_id),
                }
            )
        return result
