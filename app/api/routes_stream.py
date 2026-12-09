"""Stream lifecycle.

Capture is started explicitly by the owner (not at boot) so a headless or
locked machine does not spin ffmpeg against a display that is not there. Start
is idempotent; stop tears down every viewer *before* the capture pipeline so no
PeerConnection is left waiting on frames that will never arrive.
"""

from __future__ import annotations

import contextlib

from fastapi import APIRouter

from app.api.deps import CurrentUser, OwnerUser, StateDep
from app.core.errors import MediaError
from app.logging_conf import get_logger
from app.models.schemas import IceConfigOut, StreamInfoOut, ViewerOut
from app.settings import ice_server_dicts

router = APIRouter(prefix="/api/stream", tags=["stream"])
log = get_logger(__name__)

# Long enough for a cold GPU/driver and the first screen grab, short enough that
# a broken setup reports the ffmpeg error instead of an endless "connecting".
_VIDEO_READY_TIMEOUT_S = 10.0
_AUDIO_READY_TIMEOUT_S = 6.0


@router.get("/info", response_model=StreamInfoOut)
async def stream_info(state: StateDep) -> StreamInfoOut:
    return StreamInfoOut(**state.broadcaster.info())


@router.get("/viewers", response_model=list[ViewerOut])
async def viewers(user: CurrentUser, state: StateDep) -> list[ViewerOut]:
    """Visible to any authenticated user: the room is small and social."""
    return [ViewerOut(**entry) for entry in await state.broadcaster.list_viewers()]


@router.get("/ice-config", response_model=IceConfigOut)
async def ice_config(user: CurrentUser, state: StateDep) -> IceConfigOut:
    """ICE servers for the browser.

    Served instead of hardcoded in JS so TURN credentials rotate with the
    deployment. In a hardened setup return short-lived TURN credentials here
    (coturn ``use-auth-secret`` mode) rather than long-lived ones.
    """
    return IceConfigOut(
        ice_servers=ice_server_dicts(state.settings),
        policy=state.settings.webrtc.viewer_policy,
    )


@router.post("/start", response_model=StreamInfoOut)
async def start_stream(user: OwnerUser, state: StateDep) -> StreamInfoOut:
    if state.broadcaster.is_live:
        return StreamInfoOut(**state.broadcaster.info())
    if state.capture is None:
        raise MediaError("capture pipeline unavailable")

    try:
        await state.capture.start()
    except MediaError:
        raise
    except Exception as exc:
        raise MediaError(f"capture failed to start: {exc}") from exc

    # Do not report "live" for a stream that shows nothing: wait for the first
    # frame and surface ffmpeg's own message (locked screen, wrong display).
    if not await state.capture.await_ready(_VIDEO_READY_TIMEOUT_S):
        message = state.capture.error or "screen capture produced no frames"
        await state.capture.stop()
        raise MediaError(f"screen capture did not start: {message}")

    # Sound is optional: a machine with no loopback device still streams video,
    # and the reason is kept for the settings panel.
    if state.audio_capture is not None:
        try:
            await state.audio_capture.start()
        except MediaError as exc:
            log.warning("stream has no sound: %s", exc.message)
            state.audio_capture.error = exc.message
        else:
            if not await state.audio_capture.await_ready(_AUDIO_READY_TIMEOUT_S):
                log.warning("stream has no sound: %s", state.audio_capture.error)
                await state.audio_capture.stop()

    state.broadcaster.set_live(True)
    await state.hub.broadcast({"type": "stream", "live": True, "owner": user.username})
    return StreamInfoOut(**state.broadcaster.info())


@router.post("/stop", response_model=StreamInfoOut)
async def stop_stream(user: OwnerUser, state: StateDep) -> StreamInfoOut:
    state.broadcaster.set_live(False)
    await state.broadcaster.close_all()  # viewers first: they need a clean close

    # A recording is finalised, not abandoned: stopping the stream without this
    # would leave an unfinished file on disk.
    if state.recorder is not None and state.recorder.is_recording:
        with contextlib.suppress(Exception):
            await state.recorder.stop()

    if state.capture is not None:
        await state.capture.stop()
    if state.audio_capture is not None:
        await state.audio_capture.stop()

    await state.hub.broadcast({"type": "stream", "live": False})
    return StreamInfoOut(**state.broadcaster.info())
