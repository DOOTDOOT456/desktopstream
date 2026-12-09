"""Per-viewer aiortc tracks.

aiortc pulls frames from a track by calling ``recv()`` in a loop, then encodes
and packetises them for that one PeerConnection. Each viewer therefore gets its
own track instance, but all of them read from the *same* ``FrameSubscriber``
mailbox fed by the single capture pipeline. That is the fan-out.

Two control behaviours live here because they are per-viewer:

* **Quality** - the frame is downscaled before encoding, so a viewer on a weak
  link costs less CPU *and* less bandwidth. Downscaling upstream of the encoder
  is the only way to cut bitrate meaningfully with aiortc (which does not expose
  encoder rate control per sender).
* **Pause** - a paused viewer keeps receiving a frozen frame at 2 fps. Sending
  nothing at all lets ICE consent and the browser's jitter buffer time out; a
  slow trickle keeps the session alive and costs almost nothing.
"""

from __future__ import annotations

import asyncio
import time
from fractions import Fraction

import av
from aiortc.mediastreams import VIDEO_CLOCK_RATE, MediaStreamTrack

from app.logging_conf import get_logger
from app.media.fanout import FrameHub, FrameSubscriber

log = get_logger(__name__)

# name -> (width, height) or None to keep the source resolution
QUALITY_PRESETS: dict[str, tuple[int, int] | None] = {
    "source": None,
    "1080p": (1920, 1080),
    "720p": (1280, 720),
    "480p": (854, 480),
    "360p": (640, 360),
}

_PAUSED_FPS = 2.0


class VideoTrack(MediaStreamTrack):
    """Video track bound to one viewer, reading from the shared hub."""

    kind = "video"

    def __init__(self, hub: FrameHub, *, fps: int = 60, quality: str = "source") -> None:
        super().__init__()
        self._hub = hub
        self._fps = fps
        self._sub: FrameSubscriber = hub.subscribe()
        self._timestamp = 0
        self._step = VIDEO_CLOCK_RATE // fps
        self._quality = quality if quality in QUALITY_PRESETS else "source"
        self._paused = False
        self._frozen: av.VideoFrame | None = None
        self._last_sent = 0.0

    # -- control -------------------------------------------------------------
    def set_quality(self, quality: str) -> bool:
        if quality not in QUALITY_PRESETS:
            return False
        self._quality = quality
        return True

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def quality(self) -> str:
        return self._quality

    # -- media ---------------------------------------------------------------
    async def recv(self) -> av.VideoFrame:
        frame = await self._sub.get()

        if self._paused:
            # Send one cheap frozen frame at 2 fps instead of nothing.
            self._frozen = self._frozen or frame
            wait = (1.0 / _PAUSED_FPS) - (time.monotonic() - self._last_sent)
            if wait > 0:
                await asyncio.sleep(wait)
            frame = self._frozen

        target = QUALITY_PRESETS[self._quality]
        if target and (frame.width, frame.height) != target:
            # Downscale before encoding: this is the bandwidth lever.
            frame = frame.reformat(width=target[0], height=target[1], format="yuv420p")

        # Monotonic RTP timestamps: aiortc derives the 90 kHz clock from pts.
        frame.pts = self._timestamp
        frame.time_base = Fraction(1, VIDEO_CLOCK_RATE)
        self._timestamp += self._step
        self._last_sent = time.monotonic()
        return frame

    def stop(self) -> None:
        """Called by aiortc when the viewer's PeerConnection closes."""
        if self.readyState != "ended":
            super().stop()
        self._hub.unsubscribe(self._sub)


class AudioTrack(MediaStreamTrack):
    """Opus-bound audio track for one viewer."""

    kind = "audio"

    _SAMPLE_RATE = 48_000

    def __init__(self, hub: FrameHub) -> None:
        super().__init__()
        self._hub = hub
        self._sub: FrameSubscriber = hub.subscribe(maxsize=4)  # audio is unforgiving
        self._timestamp = 0

    async def recv(self) -> av.AudioFrame:
        frame = await self._sub.get()

        if frame.sample_rate != self._SAMPLE_RATE:
            frame = frame.reformat(sample_rate=self._SAMPLE_RATE)

        # Audio timestamps are in samples at 48 kHz.
        frame.pts = self._timestamp
        frame.time_base = Fraction(1, self._SAMPLE_RATE)
        self._timestamp += frame.samples
        return frame

    def stop(self) -> None:
        if self.readyState != "ended":
            super().stop()
        self._hub.unsubscribe(self._sub)
