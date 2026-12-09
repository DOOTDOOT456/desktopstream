"""Runtime settings, so a frozen build is configured inside the app.

A shipped ``.exe`` has no convenient way to edit ``config.yaml``, so the same
knobs are exposed here: read the effective values, change them, and they are
written to ``runtime.yaml`` beside the app and applied the next time the stream
starts. Capture is never restarted under a live stream - changing resolution
mid-stream would renegotiate every PeerConnection, so that is an honest 409
instead of a silent drop.

Owner-only: these are the broadcaster's own machine settings, not viewer
preferences.
"""

from __future__ import annotations

import asyncio

from fastapi import APIRouter
from pydantic import ValidationError

from app.api.deps import OwnerUser, StateDep
from app.core.errors import AppError, Conflict, MediaError
from app.logging_conf import get_logger
from app.media.audio_devices import list_audio_devices_cached
from app.media.capture import SystemAudioCapture
from app.media.encoder import (
    BACKEND_ORDER,
    HARDWARE_BACKENDS,
    choose_recording_encoder,
    resolve_capture_backend,
)
from app.models.schemas import AudioDeviceOut, SettingsOut, SettingsUpdate
from app.settings import ice_servers_text, parse_ice_servers
from app.state import AppState

router = APIRouter(prefix="/api/settings", tags=["settings"])
log = get_logger(__name__)


async def _snapshot(state: AppState) -> SettingsOut:
    settings = state.settings
    capabilities = state.capabilities
    available = (
        dict(capabilities.backends)
        if capabilities is not None
        else {key: False for key in BACKEND_ORDER}
    )
    av1 = (
        dict(capabilities.av1)
        if capabilities is not None
        else {key: False for key in BACKEND_ORDER}
    )
    # The list is built from this machine, so a shipped build needs no file edit
    # to pick the right device. A probe can take a second: keep it off the loop.
    devices = await asyncio.to_thread(list_audio_devices_cached)
    audio_error = state.audio_capture.error if state.audio_capture is not None else None

    recording = settings.recording
    recording_encoder = ""
    recording_label = "encoder probe unavailable"
    if capabilities is not None:
        try:
            chosen = choose_recording_encoder(capabilities, recording.codec)
        except MediaError as exc:
            recording_label = str(exc)
        else:
            recording_encoder = chosen.encoder
            recording_label = chosen.label

    return SettingsOut(
        width=settings.video.width,
        height=settings.video.height,
        fps=settings.video.fps,
        bitrate_kbps=settings.video.bitrate_kbps,
        max_bitrate_kbps=settings.video.max_bitrate_kbps,
        keyframe_interval_s=settings.video.keyframe_interval_s,
        capture_backend=settings.video.capture_backend,
        capture_size=settings.video.capture_size,
        capture_mouse=settings.video.capture_mouse,
        nvenc_preset=settings.video.nvenc_preset,
        viewer_policy=settings.webrtc.viewer_policy,
        log_level=settings.log_level,
        audio_enabled=settings.audio.enabled,
        audio_bitrate_kbps=settings.audio.bitrate_kbps,
        audio_source=settings.audio.source,
        audio_source_default=settings.env.audio_source,
        audio_devices=[
            AudioDeviceOut(name=device.name, label=device.label, loopback=device.loopback)
            for device in devices
        ],
        audio_error=audio_error,
        max_viewers=settings.webrtc.max_viewers,
        preferred_codec=(
            settings.webrtc.video_codecs[0] if settings.webrtc.video_codecs else "H264"
        ),
        signaling_per_minute=settings.security.rate_limit.signaling_per_minute,
        signaling_burst=settings.security.rate_limit.burst,
        login_per_minute=settings.security.rate_limit.login_per_minute,
        login_burst=settings.security.rate_limit.burst_login,
        host=settings.host,
        port=settings.port,
        ice_servers_text=ice_servers_text(settings),
        env_host_override=settings.env.host or "",
        env_port_override=str(settings.env.port) if settings.env.port else "",
        env_log_override=settings.env.log_level or "",
        active_backend=settings.active_backend,
        available_backends=available,
        backend_labels={key: spec.label for key, spec in HARDWARE_BACKENDS.items()},
        ffmpeg_version=capabilities.version if capabilities is not None else "unknown",
        recording_codec=recording.codec,
        recording_container=recording.container,
        recording_directory=str(settings.recording_dir),
        recording_bitrate_kbps=recording.bitrate_kbps,
        recording_encoder=recording_encoder,
        recording_label=recording_label,
        av1_backends=av1,
        av1_software=capabilities.av1_software if capabilities is not None else None,
        env_backend_override=settings.env.video_backend,
        runtime_path=str(settings.runtime_path),
        streaming=state.broadcaster.is_live,
    )


@router.get("", response_model=SettingsOut)
async def read_settings(_: OwnerUser, state: StateDep) -> SettingsOut:
    """Effective settings + detected encoders, for the in-app panel."""
    return await _snapshot(state)


@router.put("", response_model=SettingsOut)
async def update_settings(
    payload: SettingsUpdate, user: OwnerUser, state: StateDep
) -> SettingsOut:
    """Persist a partial change and re-resolve the active encoder."""
    if state.broadcaster.is_live:
        raise Conflict("stop the stream before changing encoder settings")

    changes = payload.changes()

    # The ICE box is free text, so it is parsed here and stored as the same
    # structured list config.yaml uses. An empty box = no ICE servers.
    if "ice_servers_text" in payload.model_fields_set:
        try:
            servers = parse_ice_servers(payload.ice_servers_text or "")
        except ValueError as exc:
            raise AppError(f"ICE servers: {exc}", code="invalid_settings") from exc
        changes.setdefault("webrtc", {})["ice_servers"] = servers

    if not changes:
        return await _snapshot(state)

    try:
        state.settings.save_runtime(changes)
    except ValidationError as exc:
        # The merged config is revalidated, so a bad combination is reported the
        # same way a broken config.yaml would be at boot.
        raise AppError(_readable_validation(exc), code="invalid_settings") from exc
    except OSError as exc:
        raise AppError(
            f"could not write the settings file: {exc}", code="settings_unwritable"
        ) from exc

    # Audio capture is built conditionally at startup, so toggling it has to add
    # or drop the pipeline here; the next Start stream picks it up.
    if changes.get("audio", {}).get("enabled") is not None:
        _sync_audio_capture(state)

    # The request may name a backend this machine cannot drive; resolve again so
    # the header/log never claims an encoder that will not run.
    backend = resolve_capture_backend(
        state.settings.requested_video_backend,
        state.capabilities.backends
        if state.capabilities is not None
        else {key: False for key in BACKEND_ORDER},
    )
    state.settings.set_active_backend(backend)
    log.info("%s changed settings: %s (encoding: %s)", user.username, changes, backend)
    return await _snapshot(state)


def _sync_audio_capture(state: AppState) -> None:
    """Match the audio pipeline to ``audio.enabled`` (never while live)."""
    wanted = state.settings.audio.enabled
    if wanted and state.audio_capture is None:
        state.audio_capture = SystemAudioCapture(state.settings, state.audio_hub)
    elif not wanted and state.audio_capture is not None:
        state.audio_capture = None


def _readable_validation(exc: ValidationError) -> str:
    parts: list[str] = []
    for error in exc.errors():
        where = ".".join(str(bit) for bit in error.get("loc", ()))
        message = str(error.get("msg", "invalid value"))
        parts.append(f"{where}: {message}" if where else message)
    return "; ".join(parts) or "invalid settings"
