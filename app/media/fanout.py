"""Frame fan-out: one producer, many viewers.

The capture loop runs at a fixed rate and publishes each ``av.VideoFrame`` to
every subscriber exactly once. Each subscriber owns a tiny bounded queue
(default 2 frames ≈ 33 ms at 60 fps): if a viewer's PeerConnection stalls, the
*oldest* frame is dropped for that viewer only, so the stream stays live and one
slow client cannot add latency for everyone else.

This is the fan-out boundary. Everything downstream (encoding, RTP packetising)
is per-viewer; the expensive capture and any GPU decode happen once.
"""

from __future__ import annotations

import asyncio
from typing import Generic, TypeVar

import av

from app.logging_conf import get_logger

log = get_logger(__name__)

Frame = TypeVar("Frame", av.VideoFrame, av.AudioFrame)


class FrameSubscriber(Generic[Frame]):
    """A single viewer's mailbox."""

    __slots__ = ("_queue", "dropped", "kind", "_closed")

    def __init__(self, kind: str, maxsize: int = 2) -> None:
        self._queue: asyncio.Queue[Frame] = asyncio.Queue(maxsize=maxsize)
        self.dropped = 0
        self.kind = kind
        self._closed = False

    def push(self, frame: Frame) -> None:
        """Non-blocking, drop-oldest. Called from the capture loop."""
        if self._closed:
            return
        try:
            self._queue.put_nowait(frame)
        except asyncio.QueueFull:
            try:
                self._queue.get_nowait()  # discard stale frame
                self.dropped += 1
                self._queue.put_nowait(frame)
            except (asyncio.QueueEmpty, asyncio.QueueFull):
                self.dropped += 1

    async def get(self) -> Frame:
        return await self._queue.get()

    def close(self) -> None:
        self._closed = True


class FrameHub(Generic[Frame]):
    """Multicast point for decoded media frames."""

    def __init__(self, name: str, maxsize: int = 2) -> None:
        self.name = name
        self._maxsize = maxsize
        self._subscribers: set[FrameSubscriber[Frame]] = set()
        self._last: Frame | None = None  # used to paint an instant first frame

    def subscribe(self, maxsize: int | None = None) -> FrameSubscriber[Frame]:
        sub: FrameSubscriber[Frame] = FrameSubscriber(
            kind=self.name, maxsize=maxsize or self._maxsize
        )
        self._subscribers.add(sub)
        if self._last is not None:
            sub.push(self._last)
        log.debug("%s: subscriber added (total=%d)", self.name, len(self._subscribers))
        return sub

    def unsubscribe(self, sub: FrameSubscriber[Frame]) -> None:
        self._subscribers.discard(sub)
        sub.close()
        log.debug("%s: subscriber removed (total=%d)", self.name, len(self._subscribers))

    def publish(self, frame: Frame) -> None:
        """Synchronous so the capture task never awaits a slow viewer."""
        self._last = frame
        for sub in tuple(self._subscribers):
            sub.push(frame)

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def is_live(self) -> bool:
        return self._last is not None

    def close(self) -> None:
        for sub in tuple(self._subscribers):
            sub.close()
        self._subscribers.clear()
        self._last = None
