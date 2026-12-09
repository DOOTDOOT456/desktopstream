"""Desktop and system-audio capture.

Both capturers are the same shape: build an ffmpeg command for the host OS,
read the result with PyAV, publish frames onto a ``FrameHub``. ffmpeg owns the
platform-specific nastiness (X11/Wayland/gdigrab/AVFoundation, PulseAudio
monitor sources) so this module stays readable and testable.

Blocking I/O is confined to worker threads: ``container.decode()`` is a
synchronous generator over a pipe, so each ``next()`` is awaited through
``run_in_executor``. The event loop keeps serving WebSockets while frames flow.

Both processes are supervised: an ffmpeg crash (display hot-plug, audio device
switch) restarts the pipeline with backoff instead of silently ending the
stream.
"""

from __future__ import annotations

import asyncio
import platform
import subprocess

import av

from app.core.errors import MediaError
from app.logging_conf import get_logger
from app.media.audio_devices import choose_audio_device
from app.media.binaries import resolve_ffmpeg
from app.media.encoder import HARDWARE_BACKENDS, hardware_video_args
from app.media.fanout import FrameHub
from app.settings import AudioConfig, Settings, VideoConfig

log = get_logger(__name__)

_IS_LINUX = platform.system() == "Linux"
_IS_WINDOWS = platform.system() == "Windows"
_IS_MACOS = platform.system() == "Darwin"

_FFMPEG_MISSING = (
    "ffmpeg not found: put ffmpeg.exe next to the executable, install it on PATH, "
    "or point FFMPEG_BINARY at it"
)


# -----------------------------------------------------------------------------
# Shared supervised process plumbing
# -----------------------------------------------------------------------------
class _SupervisedFFmpeg:
    """Starts ffmpeg, exposes its stdout as a PyAV container, restarts on exit."""

    name = "ffmpeg"
    # How many automatic restarts are allowed before giving up. ``None`` keeps
    # retrying for ever (a display that comes back should heal itself); audio
    # sets a small number because a wrong device name never fixes itself.
    max_restarts: int | None = None

    def __init__(self, backoff_s: float = 3.0) -> None:
        # subprocess.Popen, not asyncio's: PyAV needs a *synchronous* file object
        # for the media pipe, so ffmpeg I/O runs in a worker thread and the event
        # loop is never blocked by a frame read.
        self._proc: subprocess.Popen[bytes] | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._backoff = backoff_s
        self.restarts = 0
        self._pending = 0  # frames handed to the loop, bounded in _publish_threadsafe
        # Set when the pipeline stops for good; shown in the settings panel.
        self.error: str | None = None
        # Set by the first decoded frame, so Start stream can fail loudly instead
        # of going live on a black screen.
        self._ready = asyncio.Event()
        self._stderr_tail: list[str] = []

    # -- to implement ---------------------------------------------------------
    def build_command(self) -> list[str]:
        raise NotImplementedError

    def container_options(self) -> tuple[str, dict[str, str]]:
        """Return ``(format_name, av.open options)`` for the stdout stream."""
        raise NotImplementedError

    def on_frame(self, frame: av.VideoFrame | av.AudioFrame) -> None:
        """Consume one frame. Runs on the event loop thread - keep it quick."""
        raise NotImplementedError

    # -- lifecycle ------------------------------------------------------------
    async def start(self) -> None:
        if self._task is not None:
            return
        # Every start is a clean start: a previous stop() must not leave the
        # supervisor thinking it is shutting down (that made the second Start
        # stream after a Stop produce no frames at all).
        self._stopping = False
        self.error = None
        self.restarts = 0
        self._stderr_tail.clear()
        self._ready.clear()
        cmd = self.build_command()
        if not cmd:
            raise MediaError(f"{self.name}: unusable capture configuration")
        log.info("%s: starting %s", self.name, " ".join(cmd))
        self._task = asyncio.create_task(self._supervise(), name=f"{self.name}-loop")

    async def await_ready(self, timeout: float) -> bool:
        """Wait for the first frame. False = the pipeline never produced one.

        Letting Start stream succeed without this reported "live" for a stream
        that showed nothing (locked screen, wrong device, ffmpeg crash).
        """
        try:
            await asyncio.wait_for(self._ready.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            self.error = self.error or self.last_message() or "no frames arrived"
            return False

    def last_message(self) -> str:
        """Newest meaningful line ffmpeg wrote, for a readable error."""
        for line in reversed(self._stderr_tail):
            if line and "Last message repeated" not in line:
                return line
        return ""

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        await self._kill_proc()

    async def _kill_proc(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            await asyncio.to_thread(proc.wait, 3)
        except subprocess.TimeoutExpired:
            proc.kill()
            await asyncio.to_thread(proc.wait)

    async def _supervise(self) -> None:
        while not self._stopping:
            try:
                await self._pump()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("%s: pipeline error: %s", self.name, exc)
                self.error = self.last_message() or str(exc)
            await self._kill_proc()
            if self._stopping:
                break
            if self.max_restarts is not None and self.restarts >= self.max_restarts:
                self.error = self.error or self.last_message() or "capture stopped"
                log.error(
                    "%s: giving up after %d restarts: %s", self.name, self.restarts, self.error
                )
                break
            self.restarts += 1
            log.info("%s: restarting in %.1fs (restart #%d)", self.name, self._backoff, self.restarts)
            await asyncio.sleep(self._backoff)

    async def _pump(self) -> None:
        cmd = self.build_command()
        proc = await asyncio.to_thread(
            subprocess.Popen,
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,  # raw pipes: no hidden latency in Python buffers
        )
        self._proc = proc
        assert proc.stdout is not None and proc.stderr is not None

        # stderr carries codec warnings and dropped-frame notices; drain forever
        # in its own thread so a full pipe cannot stall ffmpeg.
        asyncio.create_task(asyncio.to_thread(self._drain_stderr, proc.stderr))

        loop = asyncio.get_running_loop()
        try:
            await asyncio.to_thread(self._read_frames, proc, loop)
        finally:
            code = await asyncio.to_thread(proc.wait)
        # A clean stop closes the pipe; anything else is a real failure and its
        # ffmpeg message is what the operator needs to see.
        if code and not self._stopping:
            raise MediaError(self.last_message() or f"ffmpeg exited with code {code}")

    def _read_frames(
        self, proc: subprocess.Popen[bytes], loop: asyncio.AbstractEventLoop
    ) -> None:
        """Worker thread: decode the ffmpeg pipe, hand frames back to the loop."""
        fmt, options = self.container_options()
        container = av.open(proc.stdout, format=fmt, options=options)
        try:
            for stream in container.streams:
                if stream.type in ("video", "audio"):
                    stream.thread_type = "AUTO"
            for frame in container.decode():
                self._publish_threadsafe(frame, loop)
        finally:
            container.close()

    def _publish_threadsafe(
        self, frame: av.VideoFrame | av.AudioFrame, loop: asyncio.AbstractEventLoop
    ) -> None:
        """Bounded hand-off across threads.

        ``FrameHub.publish`` is not thread-safe (it wakes asyncio queues), so the
        frame is marshalled onto the loop. If the loop is several frames behind,
        drop the frame here rather than growing an unbounded backlog of stale
        pictures.
        """
        if self._pending > 8:
            return
        self._pending += 1
        loop.call_soon_threadsafe(self._emit, frame)

    def _emit(self, frame: av.VideoFrame | av.AudioFrame) -> None:
        self._pending -= 1
        self._ready.set()
        try:
            self.on_frame(frame)
        except Exception as exc:  # one bad frame must not kill the pipeline
            log.debug("%s: frame dropped: %s", self.name, exc)

    def _drain_stderr(self, stream: object) -> None:
        for line in iter(stream.readline, b""):  # type: ignore[attr-defined]
            text = line.decode("utf-8", "replace").strip()
            if not text:
                continue
            self._stderr_tail.append(text)
            del self._stderr_tail[:-8]
            log.debug("ffmpeg: %s", text)


# -----------------------------------------------------------------------------
# Video
# -----------------------------------------------------------------------------
def video_input_args(cfg: VideoConfig, display: str) -> list[str]:
    """Platform capture input. ffmpeg does the platform-specific work.

    ``capture_size`` is the region grabbed from the display; the output is then
    scaled to ``width x height``. Set it to your native resolution (e.g.
    3840x2160) to downscale a 4K desktop to 1080p instead of cropping it.
    """
    if _IS_WINDOWS:
        # gdigrab grabs the desktop; mouse cursor is drawn by ffmpeg. The region
        # must be given to the *input*: without it a 4K screen is hauled through
        # the pipe at 4K and only then scaled, which is the usual reason for a
        # Windows stream that stutters on the CPU.
        args = [
            "-f", "gdigrab",
            "-framerate", str(cfg.fps),
            "-draw_mouse", "1" if cfg.capture_mouse else "0",
        ]
        if cfg.capture_size:
            width, _, height = cfg.capture_size.partition("x")
            args += ["-offset_x", "0", "-offset_y", "0", "-video_size", f"{width}x{height}"]
        return [*args, "-i", "desktop"]

    size = cfg.capture_size or f"{cfg.width}x{cfg.height}"
    if _IS_MACOS:
        # "1:none" = screen device 1, no microphone. Check `ffmpeg -f avfoundation
        # -list_devices true -i ""` for the right screen index on your machine.
        return [
            "-f", "avfoundation",
            "-capture_cursor", "1" if cfg.capture_mouse else "0",
            "-framerate", str(cfg.fps),
            "-i", "1:none",
        ]
    # Linux: X11 via x11grab is the portable default. On Wayland run the app
    # under XWayland, or swap the input for `-f pipewire -i <node>` (ffmpeg 6+).
    return [
        "-f", "x11grab",
        "-framerate", str(cfg.fps),
        "-video_size", size,
        "-draw_mouse", "1" if cfg.capture_mouse else "0",
        "-i", display if "+" in display else f"{display}+0,0",
    ]


class DesktopCapture(_SupervisedFFmpeg):
    """Screen capture -> ``FrameHub`` (one decode, N viewers)."""

    name = "video-capture"

    def __init__(self, settings: Settings, hub: FrameHub) -> None:
        super().__init__()
        self._settings = settings
        self._hub = hub

    @property
    def _cfg(self) -> VideoConfig:
        """Read live, not cached: settings saved from the panel apply on the next
        Start stream without restarting the app."""
        return self._settings.video

    def build_command(self) -> list[str]:
        ffmpeg = resolve_ffmpeg()
        if not ffmpeg:
            raise MediaError(_FFMPEG_MISSING)

        cfg = self._cfg
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin"]
        cmd += ["-probesize", "32", "-analyzeduration", "0"]  # start fast, not accurate
        cmd += video_input_args(cfg, self._settings.env.display)

        # ``active_backend`` is the setup code's probed choice (NVENC, Quick
        # Sync, AMF), never the raw "auto" request.
        backend = self._settings.active_backend
        if backend in HARDWARE_BACKENDS:
            # Hardware-encode the capture chain, then decode once for the senders.
            # Worth it on 4K/4:2:0-heavy captures where the raw pipe is the
            # bottleneck; on 1080p the raw path is cheaper (no encode+decode).
            cmd += ["-vf", f"scale={cfg.width}:{cfg.height}:flags=fast_bilinear,format=yuv420p"]
            cmd += hardware_video_args(cfg, backend)
            cmd += ["-f", "mpegts", "pipe:1"]
            return cmd

        # Raw path: yuv420p frames straight out, no encode at the capture stage.
        cmd += [
            "-vf", f"scale={cfg.width}:{cfg.height}:flags=fast_bilinear,format=yuv420p",
            "-pix_fmt", "yuv420p",
            "-f", "rawvideo", "pipe:1",
        ]
        return cmd

    def container_options(self) -> tuple[str, dict[str, str]]:
        cfg = self._cfg
        if self._settings.active_backend in HARDWARE_BACKENDS:
            return "mpegts", {}
        return "rawvideo", {
            "video_size": f"{cfg.width}x{cfg.height}",
            "pixel_format": "yuv420p",
            "framerate": str(cfg.fps),
        }

    def on_frame(self, frame: av.VideoFrame | av.AudioFrame) -> None:
        assert isinstance(frame, av.VideoFrame)
        # Normalise once here so every viewer encodes identical pixel data.
        if frame.format.name != "yuv420p":
            frame = frame.reformat(format="yuv420p")
        self._hub.publish(frame)


# -----------------------------------------------------------------------------
# Audio
# -----------------------------------------------------------------------------
def audio_input_args(cfg: AudioConfig, source: str) -> list[str]:
    """System (loopback) audio input."""
    if _IS_WINDOWS:
        # Requires a loopback device such as VB-Cable or "Stereo Mix" (chosen in
        # the settings panel). dshow buffers 500 ms of sound by default - far too
        # much for a live stream, so ask for 50 ms.
        return ["-f", "dshow", "-audio_buffer_size", "50", "-i", f"audio={source}"]
    if _IS_MACOS:
        # Needs a virtual loopback driver (BlackHole/Loopback) as the input.
        return ["-f", "avfoundation", "-i", f":{source}"]
    # PulseAudio/PipeWire: `pactl list short sources` shows "<sink>.monitor".
    # @DEFAULT_MONITOR@ follows the default sink, which is what people want.
    return ["-f", "pulse", "-i", source]


class SystemAudioCapture(_SupervisedFFmpeg):
    """Desktop audio -> ``FrameHub``, Opus on the wire.

    ``capture_backend: pcm`` lets ffmpeg emit raw s16le and lets the WebRTC
    sender do the single Opus encode (lowest latency, no double transcode).
    ``opus`` runs libopus in ffmpeg first and decodes it back, useful when you
    want a fixed, tuned Opus profile at the capture stage.
    """

    name = "audio-capture"
    # A missing or wrong device never fixes itself, so stop after a short try
    # instead of restarting ffmpeg every few seconds for the whole stream.
    max_restarts = 2

    def __init__(self, settings: Settings, hub: FrameHub) -> None:
        super().__init__()
        self._settings = settings
        self._hub = hub
        # Device this pipeline resolved to; shown in the log and the panel.
        self.device: str = ""

    @property
    def _cfg(self) -> AudioConfig:
        """Read live so an audio change from the settings panel applies next start."""
        return self._settings.audio

    def build_command(self) -> list[str]:
        ffmpeg = resolve_ffmpeg()
        if not ffmpeg:
            raise MediaError(_FFMPEG_MISSING)

        cfg = self._cfg
        # No file to edit: the saved name, or this machine's loopback device when
        # the saved name is the Linux default or a device that is not here.
        device = choose_audio_device(self._settings.audio_source)
        self.device = device.name
        cmd = [ffmpeg, "-hide_banner", "-loglevel", "warning", "-nostdin"]
        cmd += ["-thread_queue_size", "1024"]
        cmd += audio_input_args(cfg, device.capture_name)
        cmd += ["-ac", str(cfg.channels), "-ar", str(cfg.sample_rate)]

        if cfg.capture_backend == "opus":
            cmd += ["-c:a", "libopus", "-b:a", f"{cfg.bitrate_kbps}k", "-f", "ogg", "pipe:1"]
        else:
            cmd += ["-f", "s16le", "pipe:1"]
        return cmd

    def container_options(self) -> tuple[str, dict[str, str]]:
        cfg = self._cfg
        if cfg.capture_backend == "opus":
            return "ogg", {}
        return "s16le", {
            "sample_rate": str(cfg.sample_rate),
            "channels": str(cfg.channels),
        }

    def on_frame(self, frame: av.VideoFrame | av.AudioFrame) -> None:
        assert isinstance(frame, av.AudioFrame)
        # Deep-copy samples: PyAV reuses the decode buffer between frames, and
        # we hand frames to viewers that may still hold a reference.
        frame = frame.reformat(
            format="s16", layout="stereo" if self._cfg.channels == 2 else "mono",
            sample_rate=self._cfg.sample_rate,
        )
        self._hub.publish(frame)
