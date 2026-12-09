"""Pydantic schemas.

Two jobs: validate untrusted input (login, SDP, ICE, control actions) and
document the JSON the browser sees. SDP is capped in length because an
unbounded string is a cheap memory-exhaustion vector.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

# -----------------------------------------------------------------------------
# Auth
# -----------------------------------------------------------------------------
class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class RefreshRequest(BaseModel):
    refresh_token: str = Field(min_length=16, max_length=4096)


class TokenPair(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int


class UserOut(BaseModel):
    id: str
    username: str
    display_name: str
    is_broadcaster: bool = False


# -----------------------------------------------------------------------------
# Friends / presence
# -----------------------------------------------------------------------------
class FriendOut(BaseModel):
    id: str
    username: str
    display_name: str
    online: bool


# -----------------------------------------------------------------------------
# Stream / signaling
# -----------------------------------------------------------------------------
class IceCandidateIn(BaseModel):
    candidate: str = Field(max_length=2048)
    sdp_mid: str | None = Field(default=None, alias="sdpMid")
    sdp_mline_index: int | None = Field(default=None, alias="sdpMLineIndex")

    model_config = {"populate_by_name": True}


class OfferRequest(BaseModel):
    sdp: str = Field(min_length=1, max_length=65_536)
    viewer_id: str | None = Field(default=None, max_length=64)


class AnswerOut(BaseModel):
    type: Literal["answer"] = "answer"
    sdp: str
    viewer_id: str


class StreamInfoOut(BaseModel):
    live: bool
    owner: str
    viewer_count: int
    max_viewers: int
    video_codecs: list[str]
    quality_presets: list[str]

    model_config = {"extra": "forbid"}


class RecordingStatusOut(BaseModel):
    """State of the Record button plus what the last recording wrote."""

    recording: bool = False
    codec: str = ""
    encoder: str = ""
    label: str = ""
    path: str = ""
    seconds: float = 0.0
    megabytes: float = 0.0
    frames: int = 0
    # Set when ffmpeg died mid-recording (driver reset, disk full, ...).
    error: str | None = None

    model_config = {"extra": "forbid"}


class ViewerOut(BaseModel):
    viewer_id: str
    username: str
    display_name: str
    quality: str
    paused: bool
    connected_at: float
    # Populated once a stats pass has run; zeroed until then.
    bitrate_kbps: float = 0.0
    rtt_ms: float = 0.0


class IceConfigOut(BaseModel):
    ice_servers: list[dict[str, Any]]
    policy: str


# -----------------------------------------------------------------------------
# Chat / reactions / control
# -----------------------------------------------------------------------------
class ChatMessageIn(BaseModel):
    text: str = Field(min_length=1, max_length=1000)
    channel: str = Field(default="global", max_length=64)


class ChatMessageOut(BaseModel):
    type: Literal["chat"] = "chat"
    id: str
    user_id: str
    username: str
    display_name: str
    text: str
    ts: float


class ReactionIn(BaseModel):
    emoji: str = Field(min_length=1, max_length=16)


class ReactionOut(BaseModel):
    type: Literal["reaction"] = "reaction"
    user_id: str
    username: str
    emoji: str
    ts: float


ControlAction = Literal["set_quality", "pause", "resume", "request_keyframe"]


class ControlRequest(BaseModel):
    action: ControlAction
    value: str | None = Field(default=None, max_length=32)

    @field_validator("value")
    @classmethod
    def _require_value_for_quality(cls, value: str | None, info: Any) -> str | None:
        if info.data.get("action") == "set_quality" and not value:
            raise ValueError("set_quality requires a value")
        return value


class ControlOut(BaseModel):
    type: Literal["control"] = "control"
    action: str
    value: str | None = None
    user_id: str
    ts: float


# -----------------------------------------------------------------------------
# WebSocket envelope
# -----------------------------------------------------------------------------
class SignalEnvelope(BaseModel):
    """Inbound socket message. `payload` shape depends on `type`."""

    type: Literal["offer", "ice", "chat", "reaction", "control", "viewers", "ping"]
    payload: dict[str, Any] = Field(default_factory=dict)


# -----------------------------------------------------------------------------
# Runtime settings (the in-app panel a frozen build is configured from)
# -----------------------------------------------------------------------------
class AudioDeviceOut(BaseModel):
    """One capture device the panel can offer (listed from this machine)."""

    name: str
    label: str
    # True for a device that carries the sound this PC plays (VB-Cable,
    # Stereo Mix, a monitor source) rather than a microphone.
    loopback: bool = False


class SettingsOut(BaseModel):
    """Effective values plus what this machine can encode with."""

    width: int
    height: int
    fps: int
    bitrate_kbps: int
    max_bitrate_kbps: int
    keyframe_interval_s: int
    capture_backend: str
    capture_size: str | None
    capture_mouse: bool
    # NVENC preset p1 (fastest) .. p7 (best quality); only NVENC reads it.
    nvenc_preset: str
    # Who may watch: "friends" (owner's friend list) or "authenticated".
    viewer_policy: str
    # Log verbosity; LOG_LEVEL in .env wins, and a change needs a restart.
    log_level: str
    audio_enabled: bool
    audio_bitrate_kbps: int
    # Effective audio device and the fallback from .env (shown as a hint).
    audio_source: str
    audio_source_default: str
    # Devices found on this machine, so the panel is a list and not free text.
    audio_devices: list[AudioDeviceOut] = Field(default_factory=list)
    # Why audio is not running (missing loopback device, ffmpeg error).
    audio_error: str | None = None
    max_viewers: int
    # First entry of webrtc.video_codecs; aiortc sends this one.
    preferred_codec: str
    # security.rate_limit.*; a change needs a restart (buckets are built once).
    signaling_per_minute: int
    signaling_burst: int
    login_per_minute: int
    login_burst: int
    active_backend: str
    available_backends: dict[str, bool]
    backend_labels: dict[str, str]
    ffmpeg_version: str
    # Recording (the Record button): AV1 when this GPU can encode it, else H.264.
    recording_codec: str
    recording_container: str
    recording_directory: str
    recording_bitrate_kbps: int
    recording_encoder: str
    recording_label: str
    av1_backends: dict[str, bool]
    av1_software: str | None
    # Where the app listens. Changing these needs a restart: the socket is
    # opened once, at startup.
    host: str
    port: int
    # The editable ICE/TURN box (one server per line, see parse_ice_servers).
    ice_servers_text: str
    # HOST / PORT in .env win over the saved value; the panel warns about it.
    env_host_override: str = ""
    env_port_override: str = ""
    env_log_override: str = ""
    # VIDEO_BACKEND in .env wins over the saved value; the panel warns about it.
    env_backend_override: str
    runtime_path: str
    streaming: bool


class SettingsUpdate(BaseModel):
    """Partial update: only the fields present are changed."""

    width: int | None = Field(default=None, ge=320, le=7680)
    height: int | None = Field(default=None, ge=200, le=4320)
    fps: int | None = Field(default=None, ge=1, le=144)
    bitrate_kbps: int | None = Field(default=None, ge=200, le=100_000)
    max_bitrate_kbps: int | None = Field(default=None, ge=200, le=200_000)
    keyframe_interval_s: int | None = Field(default=None, ge=1, le=30)
    capture_backend: Literal["auto", "raw", "nvenc", "qsv", "amf"] | None = None
    capture_size: str | None = Field(default=None, max_length=32)
    capture_mouse: bool | None = None
    nvenc_preset: Literal["p1", "p2", "p3", "p4", "p5", "p6", "p7"] | None = None
    viewer_policy: Literal["friends", "authenticated"] | None = None
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] | None = None
    audio_enabled: bool | None = None
    audio_bitrate_kbps: int | None = Field(default=None, ge=32, le=512)
    audio_source: str | None = Field(default=None, max_length=512)
    max_viewers: int | None = Field(default=None, ge=1, le=200)
    preferred_codec: Literal["H264", "VP8"] | None = None
    signaling_per_minute: int | None = Field(default=None, ge=1, le=100_000)
    signaling_burst: int | None = Field(default=None, ge=1, le=10_000)
    login_per_minute: int | None = Field(default=None, ge=1, le=100_000)
    login_burst: int | None = Field(default=None, ge=1, le=10_000)
    recording_codec: Literal["auto", "h264", "av1"] | None = None
    recording_container: Literal["mkv", "mp4"] | None = None
    recording_directory: str | None = Field(default=None, max_length=512)
    recording_bitrate_kbps: int | None = Field(default=None, ge=200, le=100_000)
    # Network: listening address and the ICE/TURN text box.
    host: str | None = Field(default=None, max_length=253)
    port: int | None = Field(default=None, ge=1, le=65535)
    ice_servers_text: str | None = Field(default=None, max_length=4000)

    @field_validator("host")
    @classmethod
    def _clean_host(cls, value: str | None) -> str | None:
        """Blank means \"every interface\"; otherwise a name, IPv4 or IPv6."""
        if value is None:
            return None
        host = value.strip()
        if not host:
            return "0.0.0.0"
        if not re.fullmatch(r"[A-Za-z0-9._:\-\[\]]+", host):
            raise ValueError("host must be a name, an IPv4 or an IPv6 address")
        return host

    def changes(self) -> dict[str, Any]:
        """Group the patch into config sections; unset fields stay untouched."""
        data = self.model_dump(exclude_unset=True)
        changes: dict[str, Any] = {}

        video_keys = (
            "width",
            "height",
            "fps",
            "bitrate_kbps",
            "max_bitrate_kbps",
            "keyframe_interval_s",
            "capture_backend",
            "capture_mouse",
            "nvenc_preset",
        )
        video = {
            key: data.pop(key)
            for key in video_keys
            if key in data and data[key] is not None
        }
        if "capture_size" in data:
            # Empty string clears the region: capture exactly width x height.
            video["capture_size"] = data.pop("capture_size") or None
        if video:
            changes["video"] = video

        audio: dict[str, Any] = {}
        if data.get("audio_enabled") is not None:
            audio["enabled"] = data.pop("audio_enabled")
        if data.get("audio_bitrate_kbps") is not None:
            audio["bitrate_kbps"] = data.pop("audio_bitrate_kbps")
        if "audio_source" in data:
            # Empty string = fall back to AUDIO_SOURCE from .env.
            audio["source"] = (data.pop("audio_source") or "").strip()
        if audio:
            changes["audio"] = audio

        webrtc: dict[str, Any] = {}
        if data.get("max_viewers") is not None:
            webrtc["max_viewers"] = data.pop("max_viewers")
        if data.get("viewer_policy") is not None:
            webrtc["viewer_policy"] = data.pop("viewer_policy")
        if data.get("preferred_codec") is not None:
            # The list is ordered: the first codec is the one aiortc sends.
            codec = data.pop("preferred_codec")
            webrtc["video_codecs"] = [codec, "VP8" if codec == "H264" else "H264"]
        if webrtc:
            changes["webrtc"] = webrtc

        limits: dict[str, Any] = {}
        for field, key in (
            ("signaling_per_minute", "signaling_per_minute"),
            ("signaling_burst", "burst"),
            ("login_per_minute", "login_per_minute"),
            ("login_burst", "burst_login"),
        ):
            if data.get(field) is not None:
                limits[key] = data.pop(field)
        if limits:
            changes["security"] = {"rate_limit": limits}

        server: dict[str, Any] = {}
        if data.get("host") is not None:
            server["host"] = data.pop("host")
        if data.get("port") is not None:
            server["port"] = data.pop("port")
        if data.get("log_level") is not None:
            server["log_level"] = data.pop("log_level")
        if server:
            changes["server"] = server

        recording: dict[str, Any] = {}
        if data.get("recording_codec") is not None:
            recording["codec"] = data.pop("recording_codec")
        if data.get("recording_container") is not None:
            recording["container"] = data.pop("recording_container")
        if "recording_directory" in data:
            # Empty string = the default recordings folder beside the app.
            recording["directory"] = (data.pop("recording_directory") or "").strip()
        if data.get("recording_bitrate_kbps") is not None:
            recording["bitrate_kbps"] = data.pop("recording_bitrate_kbps")
        if recording:
            changes["recording"] = recording

        return changes
