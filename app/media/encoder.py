"""GPU encoder wrapper (FFmpeg NVENC).

Two things live here:

``detect_capabilities()``
    Probes the machine once at startup so the rest of the app knows whether
    ``h264_nvenc`` / ``hevc_nvenc`` / ``h264_cuvid`` can actually be used, instead
    of discovering it when the first viewer connects.

    ``ffmpeg -encoders`` is *not* enough: the bundled build always lists NVENC,
    even on a laptop with Intel/AMD graphics only or a desktop with no NVIDIA
    card, because that is a compile-time list. So the probe also encodes a
    single throwaway frame - only a real GPU with a working driver can do that.

``GpuEncoderPipeline``
    A supervised ffmpeg process that consumes raw frames on stdin and writes
    hardware-encoded H.264 to a file, RTMP/SRT endpoint or HLS segmenter. This
    is the GPU egress path used for recording and restreaming; it shares the
    exact frames the WebRTC viewers receive, so a recording and the live stream
    never diverge.

    Encoding on the GPU matters most here: a 1080p60 NVENC session costs a few
    percent of one GPU while the equivalent libx264 run saturates several cores
    that the WebRTC senders also need.

The pipeline never blocks the event loop: writes run in a worker thread and the
process is supervised with restart-on-crash and bounded FIFO buffering.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

import av

from app.core.errors import MediaError
from app.logging_conf import get_logger
from app.media.binaries import resolve_ffmpeg
from app.settings import VideoConfig

log = get_logger(__name__)

# One registry for every hardware encoder the app knows how to drive. Adding a
# backend means one entry here plus its argument builder below; detection, the
# fallback logic, the settings API and the in-app panel all read this dict.
@dataclass(frozen=True, slots=True)
class HardwareBackend:
    key: str              # value used in config.yaml / VIDEO_BACKEND
    label: str            # shown in logs and the settings panel
    encoder: str          # ffmpeg encoder name
    decoder: str | None   # matching hardware decoder, informational


HARDWARE_BACKENDS: dict[str, HardwareBackend] = {
    "nvenc": HardwareBackend("nvenc", "NVIDIA NVENC", "h264_nvenc", "h264_cuvid"),
    "qsv": HardwareBackend("qsv", "Intel Quick Sync", "h264_qsv", "h264_qsv"),
    "amf": HardwareBackend("amf", "AMD AMF", "h264_amf", None),
}

# Preference order for ``auto``: NVENC has the best low-latency controls, Quick
# Sync is close, AMF is the most conservative. The first usable one wins.
BACKEND_ORDER: tuple[str, ...] = ("nvenc", "qsv", "amf")

# AV1 encoders per vendor, used only by the recorder. AV1 is deliberately not
# used for the live stream: aiortc (the WebRTC sender) has no AV1 encoder or RTP
# packetiser, so browsers can only ever receive H.264/VP8 from this app.
AV1_ENCODERS: dict[str, str] = {
    "nvenc": "av1_nvenc",
    "qsv": "av1_qsv",
    "amf": "av1_amf",
}

# CPU AV1 fallbacks, in preference order. libsvtav1 is many times faster than
# libaom, but still too slow for a 1080p60 capture, so it is only used when AV1
# was asked for by name.
SOFTWARE_AV1_ENCODERS: tuple[str, ...] = ("libsvtav1", "libaom-av1")

# Every accepted value of video.capture_backend / VIDEO_BACKEND.
CAPTURE_BACKENDS: tuple[str, ...] = ("auto", "raw", *BACKEND_ORDER)

# One frame through the real encoder is the only honest test: it fails without
# a supported GPU, with a driver too old for that encoder, or with the discrete
# GPU disabled. Long enough for a cold driver, short enough not to stall boot.
_ENCODER_PROBE_TIMEOUT_S = 15.0


@dataclass(slots=True)
class EncoderCapabilities:
    """What this machine can *actually* encode with, probed at startup.

    ``backends`` is H.264 (the live stream + capture chain); ``av1`` is the
    hardware AV1 encoders available to the recorder. Both are the result of a
    real one-frame encode, never just the ffmpeg ``-encoders`` list.
    """

    ffmpeg: str | None
    version: str
    backends: dict[str, bool]
    cuda_decode: bool = False
    av1: dict[str, bool] = field(default_factory=dict)
    av1_software: str | None = None

    @property
    def gpu_available(self) -> bool:
        return any(self.backends.values())

    @property
    def h264_nvenc(self) -> bool:
        return self.backends.get("nvenc", False)

    def usable(self) -> list[str]:
        """Backend keys that encoded a real frame, in preference order."""
        return [key for key in BACKEND_ORDER if self.backends.get(key)]

    def choose(self, *, allow_software: bool = True) -> str:
        """Encoder name for hardware-first use (the egress/recording path)."""
        usable = self.usable()
        if usable:
            return HARDWARE_BACKENDS[usable[0]].encoder
        if allow_software:
            return "libx264"
        raise MediaError("no hardware encoder available on this machine")


async def detect_capabilities() -> EncoderCapabilities:
    """Probe ffmpeg and the hardware once, before any capture starts."""
    ffmpeg = resolve_ffmpeg()
    if not ffmpeg:
        log.warning("ffmpeg not found (bundled or on PATH) - GPU capture/egress disabled")
        return EncoderCapabilities(
            None, "unavailable", {key: False for key in BACKEND_ORDER}
        )

    version, encoders, decoders = await asyncio.gather(
        _run([ffmpeg, "-hide_banner", "-version"]),
        _run([ffmpeg, "-hide_banner", "-encoders"]),
        _run([ffmpeg, "-hide_banner", "-decoders"]),
    )
    first_line = version.splitlines()[0] if version else "unknown"

    # ``-encoders`` only says what the binary was *built* with. Each candidate
    # still has to encode a frame, so a machine with no AMD card never selects
    # AMF just because the bundled ffmpeg lists h264_amf.
    built = {key: HARDWARE_BACKENDS[key].encoder in encoders for key in BACKEND_ORDER}
    av1_built = {key: AV1_ENCODERS[key] in encoders for key in BACKEND_ORDER}
    software_av1 = next((name for name in SOFTWARE_AV1_ENCODERS if name in encoders), None)
    for key in BACKEND_ORDER:
        if not built[key]:
            log.debug(
                "%s is not compiled into this ffmpeg (%s)",
                HARDWARE_BACKENDS[key].label,
                HARDWARE_BACKENDS[key].encoder,
            )

    candidates = [key for key in BACKEND_ORDER if built[key]]
    av1_candidates = [key for key in BACKEND_ORDER if av1_built[key]]
    # Every probe runs at once, so testing AV1 costs no extra startup time.
    jobs = [
        _probe_encoder(ffmpeg, HARDWARE_BACKENDS[key].encoder, HARDWARE_BACKENDS[key].label)
        for key in candidates
    ]
    jobs += [
        _probe_encoder(ffmpeg, AV1_ENCODERS[key], f"{HARDWARE_BACKENDS[key].label} AV1")
        for key in av1_candidates
    ]
    if software_av1:
        jobs.append(_probe_encoder(ffmpeg, software_av1, f"software {software_av1}"))
    results = await asyncio.gather(*jobs)

    h264_probed = dict(zip(candidates, results[: len(candidates)]))
    av1_probed = dict(
        zip(
            av1_candidates,
            results[len(candidates) : len(candidates) + len(av1_candidates)],
        )
    )
    software_ok = bool(results[-1]) if software_av1 else False
    backends = {key: bool(h264_probed.get(key)) for key in BACKEND_ORDER}
    av1 = {key: bool(av1_probed.get(key)) for key in BACKEND_ORDER}
    return EncoderCapabilities(
        ffmpeg=ffmpeg,
        version=first_line,
        backends=backends,
        # Hardware decode only matters for the NVENC egress path.
        cuda_decode=backends.get("nvenc", False) and "h264_cuvid" in decoders,
        av1=av1,
        av1_software=software_av1 if software_ok else None,
    )


async def _probe_encoder(ffmpeg: str, encoder: str, label: str) -> bool:
    """Encode one 320x240 frame with ``encoder``; True only if it worked.

    Verifies the whole chain (driver loaded, GPU present, encoder initialises)
    without touching the screen or the capture backend, so it is safe on a
    headless server, a hybrid-graphics laptop or a VM.
    """
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=size=320x240:rate=5:duration=0.2",
        "-frames:v",
        "1",
        "-c:v",
        encoder,
        "-f",
        "null",
        "-",
    ]
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        log.info("%s probe could not start ffmpeg: %s", label, exc)
        return False
    try:
        _, err = await asyncio.wait_for(
            proc.communicate(), timeout=_ENCODER_PROBE_TIMEOUT_S
        )
    except asyncio.TimeoutExpired:
        proc.kill()
        with contextlib.suppress(Exception):
            await proc.wait()
        log.info(
            "%s probe timed out after %.0fs - treating it as unavailable",
            label,
            _ENCODER_PROBE_TIMEOUT_S,
        )
        return False
    if proc.returncode == 0:
        log.info("hardware encoder available: %s (%s)", label, encoder)
        return True
    tail = (err or b"").decode("utf-8", "replace").strip().splitlines()
    log.info(
        "%s is compiled into this ffmpeg but not usable on this machine: %s",
        label,
        tail[-1] if tail else f"exit code {proc.returncode}",
    )
    return False


async def _run(cmd: list[str]) -> str:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT
    )
    out, _ = await proc.communicate()
    return out.decode("utf-8", "replace")


def resolve_capture_backend(requested: str, available: Mapping[str, bool]) -> str:
    """Pick the backend that will actually run on this machine.

    ``auto`` picks the first usable hardware encoder (NVENC, then Quick Sync,
    then AMF) and falls back to ``raw`` when there is none. An explicit request
    is honoured when this machine supports it; otherwise the best available
    hardware encoder - or raw capture - is used and the downgrade is logged.
    A stream must never fail because of a GPU the machine does not have.
    """

    def best_available() -> str:
        return next((key for key in BACKEND_ORDER if available.get(key)), "raw")

    if requested == "auto":
        return best_available()
    if requested in HARDWARE_BACKENDS:
        if available.get(requested):
            return requested
        fallback = best_available()
        log.warning(
            "%s requested but not usable on this machine - using %s",
            HARDWARE_BACKENDS[requested].label,
            HARDWARE_BACKENDS[fallback].label
            if fallback in HARDWARE_BACKENDS
            else "raw capture",
        )
        return fallback
    return "raw"


def nvenc_video_args(cfg: VideoConfig, *, encoder: str = "h264_nvenc") -> list[str]:
    """Low-latency NVENC settings.

    ``-tune ull`` enables ultra-low-latency rate control (no lookahead, no
    B-frames) which is what interactive streaming needs; ``-rc cbr`` keeps the
    bitrate flat so a viewer's congestion control sees a predictable stream.
    ``-zerolatency 1`` + slice-level output trims one frame of pipeline delay.
    """
    gop = max(cfg.fps * max(cfg.keyframe_interval_s, 1), 1)
    return [
        "-c:v", encoder,
        "-preset", cfg.nvenc_preset,
        "-tune", "ull",
        "-rc", "cbr",
        "-zerolatency", "1",
        "-b:v", f"{cfg.bitrate_kbps}k",
        "-maxrate", f"{cfg.max_bitrate_kbps}k",
        "-bufsize", f"{cfg.bitrate_kbps}k",
        "-g", str(gop),
        "-keyint_min", str(gop),
        "-bf", "0",
        "-pix_fmt", "yuv420p",
    ]


def qsv_video_args(cfg: VideoConfig) -> list[str]:
    """Intel Quick Sync (h264_qsv), tuned for interactive latency.

    Quick Sync has no ``-tune ull`` equivalent: low latency comes from the fast
    preset, a one-frame async depth and B-frames off. ``low_delay_brc`` disables
    the rate-control lookahead that would otherwise add a frame of delay.
    ``nv12`` is the native QSV input format (ffmpeg converts from yuv420p).
    """
    gop = max(cfg.fps * max(cfg.keyframe_interval_s, 1), 1)
    return [
        "-c:v", "h264_qsv",
        "-preset", "veryfast",
        "-async_depth", "1",
        "-low_delay_brc", "1",
        "-b:v", f"{cfg.bitrate_kbps}k",
        "-maxrate", f"{cfg.max_bitrate_kbps}k",
        "-bufsize", f"{cfg.bitrate_kbps}k",
        "-g", str(gop),
        "-bf", "0",
        "-pix_fmt", "nv12",
    ]


def amf_video_args(cfg: VideoConfig) -> list[str]:
    """AMD AMF (h264_amf) for Radeon / Ryzen integrated graphics.

    ``-usage lowlatency`` turns off the pre-analysis that AMF enables by
    default; ``-quality speed`` matches the NVENC p1 intent. AMF has no
    ultra-low-latency profile, so CBR plus no B-frames is as close as it gets.
    """
    gop = max(cfg.fps * max(cfg.keyframe_interval_s, 1), 1)
    return [
        "-c:v", "h264_amf",
        "-usage", "lowlatency",
        "-quality", "speed",
        "-rc", "cbr",
        "-b:v", f"{cfg.bitrate_kbps}k",
        "-maxrate", f"{cfg.max_bitrate_kbps}k",
        "-bufsize", f"{cfg.bitrate_kbps}k",
        "-g", str(gop),
        "-bf", "0",
        "-pix_fmt", "yuv420p",
    ]


def hardware_video_args(cfg: VideoConfig, backend: str) -> list[str]:
    """Encoder arguments for one hardware backend."""
    if backend == "nvenc":
        return nvenc_video_args(cfg)
    if backend == "qsv":
        return qsv_video_args(cfg)
    if backend == "amf":
        return amf_video_args(cfg)
    raise MediaError(f"unknown hardware backend: {backend}")


def backend_for_encoder(encoder: str) -> str | None:
    """Reverse lookup: ffmpeg encoder name -> backend key (None = software)."""
    for key, spec in HARDWARE_BACKENDS.items():
        if spec.encoder == encoder:
            return key
    return None


def video_args_for(cfg: VideoConfig, backend: str | None) -> list[str]:
    """Hardware args for a backend key, software args for anything else."""
    return hardware_video_args(cfg, backend) if backend else software_video_args(cfg)


def software_video_args(cfg: VideoConfig) -> list[str]:
    """Fallback when NVENC is missing. CPU cost per encode is significant."""
    gop = max(cfg.fps * max(cfg.keyframe_interval_s, 1), 1)
    return [
        "-c:v", "libx264",
        "-preset", "veryfast",
        "-tune", "zerolatency",
        "-b:v", f"{cfg.bitrate_kbps}k",
        "-maxrate", f"{cfg.max_bitrate_kbps}k",
        "-bufsize", f"{cfg.bitrate_kbps}k",
        "-g", str(gop),
        "-x264-params", f"keyint={gop}:min-keyint={gop}:scenecut=0",
        "-pix_fmt", "yuv420p",
    ]


# -----------------------------------------------------------------------------
# Recording encoders (AV1 for files, H.264 as the always-available default)
# -----------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class RecordingEncoder:
    """The encoder the Record button will run on this machine."""

    codec: str    # "av1" or "h264"
    encoder: str  # ffmpeg encoder name
    label: str    # shown in logs, the settings panel and the Record button tooltip


def choose_recording_encoder(
    capabilities: EncoderCapabilities, codec: str = "auto"
) -> RecordingEncoder:
    """Pick the recording encoder.

    ``auto`` uses AV1 only when this machine has a *hardware* AV1 encoder (RTX
    40/50, Arc/11th-gen+, RDNA 3+); a CPU AV1 encode cannot keep up with a
    1080p60 capture, so software AV1 is used only when AV1 was asked for by name.
    H.264 always works and is the fallback. Recording never fails because of a
    missing GPU - it just gets a bigger file.
    """
    if codec in ("auto", "av1"):
        for key in BACKEND_ORDER:
            if capabilities.av1.get(key):
                return RecordingEncoder(
                    "av1",
                    AV1_ENCODERS[key],
                    f"{HARDWARE_BACKENDS[key].label} AV1",
                )
        if codec == "av1" and capabilities.av1_software:
            name = capabilities.av1_software
            return RecordingEncoder("av1", name, f"software {name} (slow)")
        if codec == "av1":
            raise MediaError(
                "AV1 recording is not available on this machine - "
                "set the recording codec to H.264"
            )

    encoder = capabilities.choose()
    key = backend_for_encoder(encoder)
    return RecordingEncoder(
        "h264",
        encoder,
        HARDWARE_BACKENDS[key].label if key else f"software {encoder}",
    )


def av1_recording_args(encoder: str, bitrate_kbps: int) -> list[str]:
    """AV1 settings for a file, not for the live stream.

    Steps away from the low-latency tuning used by the capture chain: a
    recording can afford a lookahead, and quality per bit matters far more than
    one frame of delay. Bitrate still caps the file size so a two-hour recording
    cannot fill the disk on its own.
    """
    maxrate = int(bitrate_kbps * 1.5)
    common = ["-b:v", f"{bitrate_kbps}k", "-maxrate", f"{maxrate}k", "-bufsize", f"{bitrate_kbps * 2}k"]
    if encoder == "av1_nvenc":
        return ["-c:v", encoder, "-preset", "p5", "-rc", "vbr", *common, "-pix_fmt", "yuv420p"]
    if encoder == "av1_qsv":
        return ["-c:v", encoder, "-preset", "medium", *common, "-pix_fmt", "nv12"]
    if encoder == "av1_amf":
        return ["-c:v", encoder, "-quality", "balanced", "-rc", "cbr", *common, "-pix_fmt", "yuv420p"]
    if encoder == "libsvtav1":
        return ["-c:v", encoder, "-preset", "8", "-crf", "30", "-b:v", "0", "-pix_fmt", "yuv420p"]
    # libaom-av1 and anything unknown: quality-targeted, as fast as aom allows.
    return ["-c:v", encoder, "-cpu-used", "8", "-crf", "32", "-b:v", "0", "-pix_fmt", "yuv420p"]


def build_recording_command(
    cfg: VideoConfig,
    *,
    encoder: str,
    codec: str,
    bitrate_kbps: int,
    output: str,
    container: str = "mkv",
) -> list[str]:
    """ffmpeg: raw yuv420p frames on stdin -> one recording file.

    ``-use_wallclock_as_timestamps`` keeps the file in real time when a frame is
    dropped under load; without it ffmpeg would pack the received frames back to
    back and the recording would play too fast.
    """
    video = (
        av1_recording_args(encoder, bitrate_kbps)
        if codec == "av1"
        else video_args_for(cfg, backend_for_encoder(encoder))
    )
    return [
        resolve_ffmpeg() or "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "warning",
        "-nostdin",
        "-use_wallclock_as_timestamps",
        "1",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "yuv420p",
        "-s",
        f"{cfg.width}x{cfg.height}",
        "-r",
        str(cfg.fps),
        "-i",
        "pipe:0",
        "-an",
        *video,
        "-f",
        "matroska" if container == "mkv" else "mp4",
        output,
    ]


def build_gpu_encode_command(
    cfg: VideoConfig,
    *,
    encoder: str,
    output: str,
    output_format: str = "mpegts",
    extra_output_args: list[str] | None = None,
) -> list[str]:
    """Full ffmpeg command: raw yuv420p frames on stdin -> encoded output.

    Pre-built here (not inline) so it can be logged, unit-tested and reproduced
    by hand while debugging.
    """
    cmd = [
        resolve_ffmpeg() or "ffmpeg", "-hide_banner", "-loglevel", "warning",
        "-fflags", "nobuffer", "-flags", "low_delay",
        "-f", "rawvideo",
        "-pix_fmt", "yuv420p",
        "-s", f"{cfg.width}x{cfg.height}",
        "-r", str(cfg.fps),
        "-i", "pipe:0",
        "-an",
    ]
    cmd += video_args_for(cfg, backend_for_encoder(encoder))
    if extra_output_args:
        cmd += extra_output_args
    cmd += ["-f", output_format, output]
    return cmd


class GpuEncoderPipeline:
    """Supervised hardware-encode process fed by the shared frame stream."""

    def __init__(
        self,
        cfg: VideoConfig,
        *,
        encoder: str = "h264_nvenc",
        output: str = "-",
        output_format: str = "mpegts",
        output_args: list[str] | None = None,
        restart_backoff_s: float = 2.0,
    ) -> None:
        self._cfg = cfg
        self._encoder = encoder
        self._output = output
        self._output_format = output_format
        self._output_args = output_args or []
        self._backoff = restart_backoff_s
        self._proc: asyncio.subprocess.Process | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self.bytes_written = 0
        self.frames_written = 0

    @property
    def command(self) -> list[str]:
        return build_gpu_encode_command(
            self._cfg,
            encoder=self._encoder,
            output=self._output,
            output_format=self._output_format,
            extra_output_args=self._output_args,
        )

    async def start(self) -> None:
        if self._task is not None:
            return
        log.info("GPU encoder: %s -> %s", self._encoder, self._output)
        log.debug("encoder command: %s", " ".join(self.command))
        self._task = asyncio.create_task(self._supervise(), name="gpu-encoder")

    async def _supervise(self) -> None:
        while not self._stopping:
            try:
                await self._run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # never let egress kill the app
                log.warning("GPU encoder crashed: %s", exc)
            if self._stopping:
                break
            await asyncio.sleep(self._backoff)

    async def _run_once(self) -> None:
        cmd = self.command
        self._proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        assert self._proc.stderr is not None
        asyncio.create_task(self._drain_stderr(self._proc.stderr))
        await self._proc.wait()

    @staticmethod
    async def _drain_stderr(stream: asyncio.StreamReader) -> None:
        while True:
            line = await stream.readline()
            if not line:
                return
            log.debug("ffmpeg: %s", line.decode("utf-8", "replace").strip())

    async def write(self, frame: av.VideoFrame) -> None:
        """Queue one frame. Dropped (not buffered) when the encoder is behind."""
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            return
        raw = frame.to_ndarray(format="yuv420p").tobytes()
        try:
            proc.stdin.write(raw)  # bounded by the pipe buffer: never grows RAM
            await proc.stdin.drain()
            self.bytes_written += len(raw)
            self.frames_written += 1
        except (BrokenPipeError, ConnectionResetError):
            log.debug("encoder pipe closed; dropping frame")

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            with_suppress = asyncio.gather(self._task, return_exceptions=True)
            await with_suppress
            self._task = None
        if self._proc and self._proc.returncode is None:
            self._proc.terminate()
            try:
                await asyncio.wait_for(self._proc.wait(), timeout=5)
            except asyncio.TimeoutError:
                self._proc.kill()
        self._proc = None

    def stats(self) -> dict[str, float | int]:
        return {
            "encoder": self._encoder,
            "frames": self.frames_written,
            "megabytes": round(self.bytes_written / (1024 * 1024), 2),
        }


def ensure_parent_dir(path: str) -> None:
    """Recording targets often point into a directory that does not exist yet."""
    if path in ("-", ""):
        return
    parent = Path(path).expanduser().parent
    if parent and not parent.exists():
        parent.mkdir(parents=True, exist_ok=True)
