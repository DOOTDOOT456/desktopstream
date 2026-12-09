"""Signaling + chat WebSocket.

One socket per tab, multiplexed by message ``type``:

    -> offer      {sdp, viewer_id?}      viewer -> server
    <- answer     {sdp, viewer_id}       server -> viewer
    <-> ice       {candidate, viewer_id} trickle, both directions
    -> chat       {text}
    -> reaction   {emoji}
    -> control    {action, value}        own stream, or every stream if owner
    -> viewers                           request the current viewer list
    <- presence   {user_id, online}      pushed to friends
    <- stream     {live}                 pushed to everyone

Authentication happens before ``accept()``: an unauthenticated socket is closed
with 4401 instead of being allowed to send frames. Every inbound message is
charged to the same token bucket as the REST signaling endpoints.
"""

from __future__ import annotations

import json
import time

from fastapi import APIRouter, Depends, Query, WebSocket, WebSocketDisconnect

from app.api.deps import authenticate_token, get_state
from app.core.errors import AppError, AuthenticationError
from app.logging_conf import get_logger
from app.models.schemas import ChatMessageIn, ControlRequest, ReactionIn
from app.state import AppState

log = get_logger(__name__)
router = APIRouter()

_CLOSE_UNAUTHORIZED = 4401
_CLOSE_POLICY = 4403


def _error(message: str, code: str = "error") -> dict:
    return {"type": "error", "error": {"code": code, "message": message}}


@router.websocket("/ws")
async def signaling_socket(
    websocket: WebSocket,
    token: str | None = Query(default=None),
    state: AppState = Depends(get_state),
) -> None:
    if not token:
        await websocket.close(code=_CLOSE_UNAUTHORIZED)
        return
    try:
        user = await authenticate_token(state, token)
    except AuthenticationError:
        await websocket.close(code=_CLOSE_UNAUTHORIZED)
        return

    await websocket.accept()
    conn = await state.hub.register(user.id, websocket)
    await state.presence.connect(user.id)

    # One snapshot on connect: the client renders immediately, without a
    # request waterfall before it can show anything.
    await websocket.send_json(
        {
            "type": "hello",
            "user": user.public(),
            "is_broadcaster": user.id == state.owner_id,
            "stream": state.broadcaster.info(),
            "viewers": await state.broadcaster.list_viewers(),
            "friends": await state.friends.list_friends(user.id, state.presence),
            "history": state.chat.history()[-50:],
        }
    )

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                await websocket.send_json(_error("malformed JSON", "bad_request"))
                continue
            await _dispatch(state, user, payload, websocket)
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # never leak a traceback to the socket
        log.warning("socket error for %s: %s", user.username, exc)
    finally:
        await state.hub.unregister(user.id, conn)
        await state.presence.disconnect(user.id)


async def _dispatch(state: AppState, user, payload: dict, websocket: WebSocket) -> None:
    kind = payload.get("type")

    try:
        await state.signaling_limiter.acquire(f"user:{user.id}")
    except AppError:
        await websocket.send_json(_error("rate limit exceeded", "rate_limited"))
        return

    try:
        if kind == "offer":
            await _on_offer(state, user, payload, websocket)
        elif kind == "ice":
            viewer_id = str(payload.get("viewer_id", ""))
            await state.broadcaster.handle_ice(viewer_id, payload.get("candidate") or {})
        elif kind == "chat":
            message = ChatMessageIn(text=str(payload.get("text", "")))
            await state.chat.post(user, message.text, message.channel)
        elif kind == "reaction":
            reaction = ReactionIn(emoji=str(payload.get("emoji", "")))
            await state.chat.post_reaction(user, reaction.emoji)
        elif kind == "control":
            await _on_control(state, user, payload)
        elif kind == "viewers":
            await websocket.send_json(
                {"type": "viewers", "viewers": await state.broadcaster.list_viewers()}
            )
        elif kind == "ping":
            await websocket.send_json({"type": "pong", "ts": time.time()})
        else:
            await websocket.send_json(_error(f"unknown message type: {kind}", "bad_request"))
    except AppError as exc:
        await websocket.send_json(_error(exc.message, exc.code))
    except Exception as exc:
        log.exception("dispatch failed for %s/%s", user.username, kind)
        await websocket.send_json(_error("internal error", "internal"))


async def _on_offer(state: AppState, user, payload: dict, websocket: WebSocket) -> None:
    allowed = await state.friends.can_view(
        user.id, state.owner_id, policy=state.settings.webrtc.viewer_policy
    )
    if not allowed:
        await websocket.send_json(_error("not allowed to view this stream", "permission_denied"))
        return

    answer = await state.broadcaster.handle_offer(
        user=user,
        sdp=str(payload.get("sdp", "")),
        viewer_id=payload.get("viewer_id"),
    )
    await websocket.send_json({"type": "answer", **answer})


async def _on_control(state: AppState, user, payload: dict) -> None:
    request = ControlRequest(action=payload.get("action"), value=payload.get("value"))

    if user.id == state.owner_id:
        # Owner drives everyone (that is what the control panel does).
        await state.broadcaster.apply_control_global(request.action, request.value)
        return

    # A viewer may only adjust their own stream.
    viewer = state.broadcaster.viewer_for_user(user.id)
    if viewer is None:
        raise AppError("no active session for this control")
    await state.broadcaster.apply_control(viewer, request.action, request.value)
