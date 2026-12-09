"""Friends list with presence.

Presence is read from the live ``PresenceManager`` on every request, so an
opened tab that reconnects immediately shows the right dot. Change events are
pushed over the WebSocket (see the ``presence`` message type) rather than polled.
"""

from __future__ import annotations

from fastapi import APIRouter

from app.api.deps import CurrentUser, StateDep
from app.models.schemas import FriendOut

router = APIRouter(prefix="/api/friends", tags=["friends"])


@router.get("", response_model=list[FriendOut])
async def list_friends(user: CurrentUser, state: StateDep) -> list[FriendOut]:
    entries = await state.friends.list_friends(user.id, state.presence)
    return [FriendOut(**entry) for entry in entries]


@router.get("/presence", response_model=dict[str, bool])
async def presence_snapshot(user: CurrentUser, state: StateDep) -> dict[str, bool]:
    """Online flag for every user this account may see."""
    visible = await state.friends.friend_ids(user.id)
    visible.add(user.id)
    snapshot = state.presence.snapshot()
    return {uid: snapshot.get(uid, False) for uid in visible}
