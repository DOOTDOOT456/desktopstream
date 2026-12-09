"""Recording control (stream owner only).

One button: start writes the live stream to a file, stop finalises it. The codec
comes from the settings panel - ``auto`` picks AV1 when this machine has a
hardware AV1 encoder and H.264 otherwise, so a machine without AV1 still
records. AV1 is deliberately recording-only: the WebRTC sender has no AV1, so
the live stream is always H.264.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import APIRouter

from app.api.deps import OwnerUser, StateDep
from app.core.errors import AppError, Conflict
from app.logging_conf import get_logger
from app.media.encoder import choose_recording_encoder
from app.media.recording import Recorder
from app.models.schemas import RecordingStatusOut
from app.settings import Settings
from app.state import AppState

router = APIRouter(prefix="/api/recording", tags=["recording"])
log = get_logger(__name__)


def _status(state: AppState) -> RecordingStatusOut:
    if state.recorder is None:
        return RecordingStatusOut()
    return RecordingStatusOut(**state.recorder.status())


def _recording_path(settings: Settings) -> Path:
    directory = settings.recording_dir
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return directory / f"desktopstream-{stamp}.{settings.recording.container}"


@router.get("", response_model=RecordingStatusOut)
async def recording_status(_: OwnerUser, state: StateDep) -> RecordingStatusOut:
    """Current session, or the last one that finished (with its file path)."""
    return _status(state)


@router.post("/start", response_model=RecordingStatusOut)
async def start_recording(user: OwnerUser, state: StateDep) -> RecordingStatusOut:
    if state.recorder is not None and state.recorder.is_recording:
        return _status(state)
    if not state.broadcaster.is_live:
        raise Conflict("start the stream before recording")
    if state.capabilities is None:
        raise AppError("encoder probing has not finished yet", code="not_ready")

    # AV1 when this machine can encode it, H.264 otherwise; an explicit AV1
    # request on a machine without it is a readable error, not a crash.
    encoder = choose_recording_encoder(
        state.capabilities, state.settings.recording.codec
    )

    try:
        path = _recording_path(state.settings)
    except OSError as exc:
        raise AppError(
            f"could not create the recording folder: {exc}",
            code="recording_unwritable",
        ) from exc

    recorder = Recorder(state.settings, state.video_hub, encoder, path)
    try:
        await recorder.start()
    except OSError as exc:
        await recorder.stop()
        raise AppError(
            f"could not start ffmpeg: {exc}", code="recording_failed"
        ) from exc

    state.recorder = recorder
    log.info("%s started recording (%s) -> %s", user.username, encoder.label, path)
    return _status(state)


@router.post("/stop", response_model=RecordingStatusOut)
async def stop_recording(user: OwnerUser, state: StateDep) -> RecordingStatusOut:
    if state.recorder is None:
        return _status(state)
    await state.recorder.stop()
    status = _status(state)
    log.info("%s stopped recording: %s", user.username, status.path)
    return status
