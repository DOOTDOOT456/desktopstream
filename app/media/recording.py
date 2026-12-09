"""Record the live stream to a file, with hardware AV1 when the GPU supports it.

The recorder is a second consumer of the same ``FrameHub`` the viewers read
from, so a recording contains exactly the frames the room saw. Frames go to
ffmpeg as raw yuv420p on stdin.

AV1 is a recording-only choice: aiortc (the WebRTC sender) has no AV1 encoder,
so the live stream always stays H.264. The codec is picked by
``choose_recording_encoder`` - AV1 when the machine really can encode it,
H.264 otherwise - so pressing Record can never fail because of a GPU.

Stopping closes ffmpeg's stdin, which lets it write the container index and
exit cleanly; the recording is playable straight away.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from pathlib import Path

from app.logging_conf import get_logger
from app.media.encoder import RecordingEncoder, build_recording_command
from app.media.fanout import FrameHub, FrameSubscriber
from app.settings import Settings

log = get_logger(__name__)

# Time ffmpeg gets to finish the file after stdin closes. A 4K recording can
# take a moment to flush the last GOP; killing sooner would truncate it.
_STOP_TIMEOUT_S = 20.0


class Recorder:
    """One recording session: a frame subscriber plus an ffmpeg process."""

    def __init__(
        self,
        settings: Settings,
        hub: FrameHub,
        encoder: RecordingEncoder,
        path: Path,
    ) -> None:
        self._settings = settings
        self._hub = hub
        self._encoder = encoder
        self.path = path
        # Small queue on purpose: a recording must not grow RAM when the disk
        # or the encoder falls behind - the newest frames win.
        self._sub: FrameSubscriber = hub.subscribe(maxsize=4)
        self._proc: asyncio.subprocess.Process | None = None
        self._pump_task: asyncio.Task[None] | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._stopping = False
        self.error: str | None = None
        self.frames = 0
        self.started_at = 0.0
        self.stopped_at: float | None = None

    # -- lifecycle ------------------------------------------------------------
    @property
    def is_recording(self) -> bool:
        return (
            self._proc is not None
            and self._proc.returncode is None
            and not self._stopping
            and self.error is None
        )

    async def start(self) -> None:
        cfg = self._settings.video
        # The route creates the folder, but a recorder built directly (tests,
        # scripts) must not depend on that.
        self.path.parent.mkdir(parents=True, exist_ok=True)
        recording = self._settings.recording
        cmd = build_recording_command(
            cfg,
            encoder=self._encoder.encoder,
            codec=self._encoder.codec,
            bitrate_kbps=recording.bitrate_kbps,
            output=str(self.path),
            container=recording.container,
        )
        log.info(
            "recording: %s (%s) -> %s",
            self._encoder.label,
            self._encoder.encoder,
            self.path,
        )
        log.debug("recording command: %s", " ".join(cmd))

        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        self.started_at = time.time()
        self._pump_task = asyncio.create_task(self._pump(), name="recording-pump")
        self._watch_task = asyncio.create_task(self._watch(), name="recording-watch")

    async def stop(self) -> None:
        """Finalise the file. Safe to call twice and on a recorder that failed."""
        if self._stopping:
            return
        self._stopping = True
        proc = self._proc

        if self._pump_task is not None:
            self._pump_task.cancel()
            await asyncio.gather(self._pump_task, return_exceptions=True)
            self._pump_task = None

        if proc is not None and proc.returncode is None:
            # Closing stdin is the graceful path: ffmpeg writes the trailer and
            # exits. Killing it would leave an unplayable file.
            if proc.stdin is not None:
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            try:
                await asyncio.wait_for(proc.wait(), timeout=_STOP_TIMEOUT_S)
            except asyncio.TimeoutError:
                log.warning(
                    "recording did not finish in %.0fs - killing ffmpeg; "
                    "the file may be missing its index",
                    _STOP_TIMEOUT_S,
                )
                proc.kill()
                with contextlib.suppress(Exception):
                    await proc.wait()

        if self._watch_task is not None:
            await asyncio.gather(self._watch_task, return_exceptions=True)
            self._watch_task = None

        self.stopped_at = time.time()
        self._proc = None
        self._hub.unsubscribe(self._sub)
        log.info(
            "recording finished: %s (%d frames, %.1f MB)",
            self.path,
            self.frames,
            self.megabytes,
        )

    # -- workers --------------------------------------------------------------
    async def _pump(self) -> None:
        """Copy hub frames into ffmpeg's stdin until it goes away."""
        while True:
            frame = await self._sub.get()
            proc = self._proc
            if proc is None or proc.stdin is None or proc.returncode is not None:
                return
            try:
                proc.stdin.write(frame.to_ndarray(format="yuv420p").tobytes())
                await proc.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                return
            self.frames += 1

    async def _watch(self) -> None:
        """Log ffmpeg's diagnostics and keep the last lines for the UI."""
        proc = self._proc
        if proc is None or proc.stderr is None:
            return
        lines: list[str] = []
        while True:
            line = await proc.stderr.readline()
            if not line:
                break
            text = line.decode("utf-8", "replace").strip()
            if not text:
                continue
            log.debug("ffmpeg: %s", text)
            lines.append(text)
            del lines[:-5]
        code = await proc.wait()
        if self._stopping or code == 0:
            return
        # An encoder that dies mid-recording (driver reset, GPU removed) must
        # surface as a readable message, not a button that stays "recording".
        self.error = lines[-1] if lines else f"ffmpeg exited with code {code}"
        log.warning("recording stopped: %s", self.error)

    # -- reporting ------------------------------------------------------------
    @property
    def seconds(self) -> float:
        end = self.stopped_at or time.time()
        return max(0.0, end - self.started_at) if self.started_at else 0.0

    @property
    def megabytes(self) -> float:
        try:
            return round(self.path.stat().st_size / (1024 * 1024), 1)
        except OSError:
            return 0.0

    def status(self) -> dict[str, object]:
        return {
            "recording": self.is_recording,
            "codec": self._encoder.codec,
            "encoder": self._encoder.encoder,
            "label": self._encoder.label,
            "path": str(self.path),
            "seconds": round(self.seconds, 1),
            "megabytes": self.megabytes,
            "frames": self.frames,
            "error": self.error,
        }
