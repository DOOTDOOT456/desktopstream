"""Multi-viewer WebRTC broadcast manager.

Flow
----
1. The browser (viewer) creates an ``RTCPeerConnection``, adds a recvonly
   transceiver pair and sends an offer over the signaling WebSocket.
2. ``handle_offer()`` builds a server-side PeerConnection, attaches one
   ``VideoTrack`` and one ``AudioTrack`` (each reading from the shared capture
   hub), sets the remote description and returns the answer.
3. Server ICE candidates are trickled back over the same socket; viewer
   candidates arrive as ``ice`` messages and are added here.

Every viewer is an independent PeerConnection with its own DTLS/SRTP keys and
its own senders, but they all consume the same decoded capture frames - the
fan-out boundary lives in ``FrameHub``, not here.

Security: a viewer may only connect while the stream is live and only if the
viewer policy allows it. SDP is validated by aiortc on ``setRemoteDescription``,
and every inbound DataChannel message is rate limited and size capped.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from aiortc import (
    RTCConfiguration,
    RTCIceServer,
    RTCPeerConnection,
    RTCRtpSender,
    RTCSessionDescription,
)
from aiortc.sdp import candidate_from_sdp

from app.core.errors import AppError, Conflict, MediaError
from app.core.hub import RealtimeHub
from app.core.ratelimit import TokenBucketLimiter
from app.logging_conf import get_logger
from app.media.fanout import FrameHub
from app.media.tracks import QUALITY_PRESETS, AudioTrack, VideoTrack
from app.services.chat import ChatService
from app.services.users import User
from app.settings import Settings

log = get_logger(__name__)

_MAX_DC_MESSAGE = 8 * 1024  # bytes; a chat line or a control verb, never more


def video_codec_preferences(names: list[str]) -> list[Any]:
    """Configured codec names (H264, VP8) -> aiortc capabilities, in order.

    Unknown names are skipped, so a typo in config.yaml leaves the default
    negotiation alone instead of breaking every viewer. aiortc sends the first
    codec of the negotiated list, which is how "preferred codec" takes effect.
    """
    available = RTCRtpSender.getCapabilities("video").codecs
    preferences: list[Any] = []
    for name in names:
        mime = f"video/{name}".lower()
        for codec in available:
            if codec.mimeType.lower() == mime and codec not in preferences:
                preferences.append(codec)
    return preferences


def _candidate_to_json(candidate: Any) -> dict[str, Any] | None:
    """Serialise an aiortc candidate into the browser's ICECandidateInit shape."""
    if candidate is None:
        return None
    text = (
        f"candidate:{candidate.foundation} {candidate.component} {candidate.protocol} "
        f"{candidate.priority} {candidate.ip} {candidate.port} typ {candidate.type}"
    )
    if candidate.type != "host" and candidate.rel_addr:
        text += f" raddr {candidate.rel_addr} rport {candidate.rel_port}"
    if candidate.tcp_type:
        text += f" tcptype {candidate.tcp_type}"
    return {
        "candidate": text,
        "sdpMid": candidate.sdpMid,
        "sdpMLineIndex": candidate.sdpMLineIndex,
        "usernameFragment": candidate.usernameFragment,
    }


@dataclass(slots=True)
class Viewer:
    id: str
    user: User
    pc: RTCPeerConnection
    video: VideoTrack
    audio: AudioTrack | None = None
    channel: Any = None
    connected_at: float = field(default_factory=time.time)
    # Candidates that raced ahead of the remote description (browsers start
    # gathering immediately after setLocalDescription).
    pending_ice: list[dict[str, Any]] = field(default_factory=list)

    def summary(self, *, bitrate_kbps: float = 0.0, rtt_ms: float = 0.0) -> dict[str, Any]:
        return {
            "viewer_id": self.id,
            "username": self.user.username,
            "display_name": self.user.display_name,
            "quality": self.video.quality,
            "paused": self.video.paused,
            "connected_at": self.connected_at,
            "bitrate_kbps": round(bitrate_kbps, 1),
            "rtt_ms": round(rtt_ms, 1),
        }


class BroadcastManager:
    def __init__(
        self,
        *,
        settings: Settings,
        video_hub: FrameHub,
        audio_hub: FrameHub,
        chat: ChatService,
        hub: RealtimeHub,
        owner_id: str,
    ) -> None:
        self._settings = settings
        self._video_hub = video_hub
        self._audio_hub = audio_hub
        self._chat = chat
        self._hub = hub
        self._owner_id = owner_id
        self._viewers: dict[str, Viewer] = {}
        self._live = False
        self._lock = asyncio.Lock()
        self._dc_limiter = TokenBucketLimiter(capacity=60, refill_per_minute=240, name="datachannel")
        self._ice_servers = [
            RTCIceServer(
                urls=list(server.urls),
                username=server.username,
                credential=server.credential,
            )
            for server in settings.webrtc.ice_servers
        ]

    # -- state ---------------------------------------------------------------
    @property
    def is_live(self) -> bool:
        return self._live

    def set_live(self, live: bool) -> None:
        self._live = live

    @property
    def viewer_count(self) -> int:
        return len(self._viewers)

    def get_viewer(self, viewer_id: str) -> Viewer | None:
        return self._viewers.get(viewer_id)

    def viewer_for_user(self, user_id: str) -> Viewer | None:
        """Newest session for a user (a tab reload may briefly leave two)."""
        match: Viewer | None = None
        for viewer in self._viewers.values():
            if viewer.user.id == user_id and (match is None or viewer.connected_at > match.connected_at):
                match = viewer
        return match

    # -- signaling -----------------------------------------------------------
    async def handle_offer(
        self,
        *,
        user: User,
        sdp: str,
        viewer_id: str | None = None,
    ) -> dict[str, Any]:
        """Accept a viewer offer and return the answer."""
        if not self._live:
            raise MediaError("the stream is offline")

        async with self._lock:
            if viewer_id and viewer_id in self._viewers:
                # Re-offer after a network change: tear the old PC down first.
                await self._close_viewer_unlocked(viewer_id)
            elif len(self._viewers) >= self._settings.webrtc.max_viewers:
                raise Conflict("viewer limit reached")

            config = RTCConfiguration(iceServers=self._ice_servers)
            pc = RTCPeerConnection(configuration=config)
            video = VideoTrack(self._video_hub, fps=self._settings.video.fps)
            audio = AudioTrack(self._audio_hub) if self._settings.audio.enabled else None

            viewer = Viewer(
                id=viewer_id or uuid.uuid4().hex[:16],
                user=user,
                pc=pc,
                video=video,
                audio=audio,
            )
            self._viewers[viewer.id] = viewer

        self._wire_peer(viewer)
        pc.addTrack(video)
        # Answer-side codec order: set before the remote description so the
        # answer and the sender both use the configured preference.
        preferences = video_codec_preferences(self._settings.webrtc.video_codecs)
        if preferences:
            for transceiver in pc.getTransceivers():
                if transceiver.kind == "video":
                    transceiver.setCodecPreferences(preferences)
        if audio is not None:
            pc.addTrack(audio)

        try:
            await pc.setRemoteDescription(RTCSessionDescription(sdp=sdp, type="offer"))
            answer = await pc.createAnswer()
            await pc.setLocalDescription(answer)
        except Exception as exc:
            log.warning("offer failed for %s: %s", user.username, exc)
            await self.close_viewer(viewer.id)
            raise MediaError("could not negotiate the stream") from exc

        # Remote description exists now: replay anything that arrived early.
        if viewer.pending_ice:
            queued, viewer.pending_ice = viewer.pending_ice, []
            for payload in queued:
                await self.handle_ice(viewer.id, payload)

        local = pc.localDescription
        assert local is not None

        log.info("viewer joined: %s (%s), total=%d", user.username, viewer.id, len(self._viewers))
        await self._announce_viewers()

        return {"type": "answer", "sdp": local.sdp, "viewer_id": viewer.id}

    async def handle_ice(self, viewer_id: str, payload: dict[str, Any]) -> None:
        """Add a trickled viewer candidate."""
        viewer = self._viewers.get(viewer_id)
        if viewer is None:
            return  # viewer already gone; stale candidate
        if viewer.pc.remoteDescription is None:
            # Buffer instead of dropping: this race is normal, not an error.
            if len(viewer.pending_ice) < 128:
                viewer.pending_ice.append(payload)
            return
        raw = str(payload.get("candidate", ""))
        if raw.startswith("candidate:"):
            raw = raw[len("candidate:"):]
        if not raw:
            return  # end-of-candidates marker
        try:
            candidate = candidate_from_sdp(raw)
            candidate.sdpMid = payload.get("sdpMid")
            candidate.sdpMLineIndex = payload.get("sdpMLineIndex")
            await viewer.pc.addIceCandidate(candidate)
        except Exception as exc:
            log.debug("ignoring ICE candidate for %s: %s", viewer_id, exc)

    def _wire_peer(self, viewer: Viewer) -> None:
        pc = viewer.pc

        @pc.on("icecandidate")
        def _on_ice(candidate: Any) -> None:
            # aiortc may invoke this synchronously: never block the emitter.
            asyncio.create_task(self._send_ice(viewer, candidate))

        @pc.on("datachannel")
        def _on_datachannel(channel: Any) -> None:
            viewer.channel = channel
            log.debug("datachannel open for %s: %s", viewer.id, channel.label)

            @channel.on("message")
            def _on_message(message: Any) -> None:
                # aiortc invokes this synchronously; hand off to the loop.
                asyncio.create_task(self._handle_channel_message(viewer, message))

            @channel.on("close")
            def _on_close() -> None:
                viewer.channel = None

        @pc.on("connectionstatechange")
        def _on_state() -> None:
            state = pc.connectionState
            log.debug("viewer %s connection state: %s", viewer.id, state)
            if state in ("failed", "closed"):
                asyncio.create_task(self.close_viewer(viewer.id))

    async def _send_ice(self, viewer: Viewer, candidate: Any) -> None:
        payload = _candidate_to_json(candidate)
        if payload is None:
            return  # gathering finished
        await self._hub.send_to(
            viewer.user.id, {"type": "ice", "viewer_id": viewer.id, "candidate": payload}
        )

    # -- DataChannel ---------------------------------------------------------
    async def _handle_channel_message(self, viewer: Viewer, message: Any) -> None:
        if not isinstance(message, str) or len(message) > _MAX_DC_MESSAGE:
            return
        try:
            await self._dc_limiter.acquire(viewer.id)
        except AppError:
            return  # silent drop: a flooded channel must not be amplified

        try:
            data = json.loads(message)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return

        kind = data.get("type")
        if kind == "chat":
            text = str(data.get("text", "")).strip()[:1000]
            if text:
                await self._chat.post(viewer.user, text)
        elif kind == "reaction":
            emoji = str(data.get("emoji", "")).strip()[:16]
            if emoji:
                await self._chat.post_reaction(viewer.user, emoji)
        elif kind == "control":
            await self.apply_control(
                viewer, str(data.get("action", "")), data.get("value"), from_viewer=True
            )
        elif kind == "viewers":
            self._dc_send(viewer, {"type": "viewers", "viewers": await self.list_viewers()})
        elif kind == "ping":
            self._dc_send(viewer, {"type": "pong", "ts": time.time()})

    @staticmethod
    def _dc_send(viewer: Viewer, payload: dict[str, Any]) -> None:
        channel = viewer.channel
        if channel is not None and getattr(channel, "readyState", "") == "open":
            try:
                channel.send(json.dumps(payload))
            except Exception as exc:  # channel closed between check and send
                log.debug("datachannel send failed: %s", exc)

    async def broadcast_datachannel(self, payload: dict[str, Any]) -> None:
        for viewer in tuple(self._viewers.values()):
            self._dc_send(viewer, payload)

    # -- control -------------------------------------------------------------
    async def apply_control(
        self,
        viewer: Viewer,
        action: str,
        value: str | None = None,
        *,
        from_viewer: bool = False,
    ) -> dict[str, Any]:
        """Per-viewer control actions.

        A viewer may control only its own stream. Global actions (apply to every
        viewer) are accepted from the broadcaster only - enforced by the caller
        in the WebSocket route via ``is_from_owner``.
        """
        applied = True
        if action == "set_quality":
            applied = viewer.video.set_quality(value or "source")
        elif action == "pause":
            viewer.video.pause()
        elif action == "resume":
            viewer.video.resume()
        elif action == "request_keyframe":
            # aiortc answers the browser's PLI automatically; the receiver will
            # recover on the next IDR. Nothing to force from here.
            applied = True
        else:
            apply_error = AppError(f"unknown control action: {action}")
            raise apply_error

        payload = {
            "type": "control",
            "action": action,
            "value": value if applied else None,
            "user_id": viewer.user.id,
            "applied": applied,
            "ts": time.time(),
        }
        self._dc_send(viewer, payload)
        await self._hub.send_to(viewer.user.id, payload)
        return payload

    async def apply_control_global(self, action: str, value: str | None = None) -> None:
        """Broadcaster-side control applied to every connected viewer."""
        for viewer in tuple(self._viewers.values()):
            try:
                await self.apply_control(viewer, action, value)
            except AppError:
                continue

    # -- viewer bookkeeping --------------------------------------------------
    async def list_viewers(self) -> list[dict[str, Any]]:
        summaries: list[dict[str, Any]] = []
        for viewer in tuple(self._viewers.values()):
            bitrate, rtt = 0.0, 0.0
            try:
                bitrate, rtt = await self._read_stats(viewer)
            except Exception:  # stats are best-effort, never fatal
                pass
            summaries.append(viewer.summary(bitrate_kbps=bitrate, rtt_ms=rtt))
        return summaries

    @staticmethod
    async def _read_stats(viewer: Viewer) -> tuple[float, float]:
        report = await viewer.pc.getStats()
        bitrate_kbps = 0.0
        rtt_ms = 0.0
        for stat in report.values():
            kind = getattr(stat, "kind", None)
            if getattr(stat, "type", "") == "outbound-rtp" and kind == "video":
                target = getattr(stat, "targetBitrate", 0) or 0
                if target:
                    bitrate_kbps = target / 1000.0
            elif getattr(stat, "type", "") == "remote-inbound-rtp" and kind == "video":
                rtt = getattr(stat, "roundTripTime", None)
                if rtt:
                    rtt_ms = float(rtt) * 1000.0
        return bitrate_kbps, rtt_ms

    async def _announce_viewers(self) -> None:
        payload = {"type": "viewers", "viewers": await self.list_viewers()}
        await self.broadcast_datachannel(payload)
        await self._hub.broadcast(payload)

    async def _close_viewer_unlocked(self, viewer_id: str) -> None:
        viewer = self._viewers.pop(viewer_id, None)
        if viewer is None:
            return
        try:
            await viewer.pc.close()
        except Exception:
            pass

    async def close_viewer(self, viewer_id: str) -> None:
        async with self._lock:
            existed = viewer_id in self._viewers
            await self._close_viewer_unlocked(viewer_id)
        if existed:
            log.info("viewer left: %s, total=%d", viewer_id, len(self._viewers))
            await self._announce_viewers()

    async def close_user_sessions(self, user_id: str) -> None:
        """Drop every session belonging to a user (logout / token revocation)."""
        for viewer in [v for v in self._viewers.values() if v.user.id == user_id]:
            await self.close_viewer(viewer.id)

    async def close_all(self) -> None:
        self._live = False
        async with self._lock:
            ids = list(self._viewers)
            for viewer_id in ids:
                await self._close_viewer_unlocked(viewer_id)
        if ids:
            log.info("closed %d viewer sessions", len(ids))

    # -- description for the UI ---------------------------------------------
    def presets(self) -> list[str]:
        return list(QUALITY_PRESETS)

    def info(self) -> dict[str, Any]:
        return {
            "live": self._live,
            "owner": self._owner_id,
            "viewer_count": len(self._viewers),
            "max_viewers": self._settings.webrtc.max_viewers,
            "video_codecs": list(self._settings.webrtc.video_codecs),
            "quality_presets": self.presets(),
        }
