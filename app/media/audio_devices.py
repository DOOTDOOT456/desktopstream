"""Audio input devices: list them, and pick one this OS can really capture.

Each platform names audio inputs differently and none of them has a portable
"system sound" source:

* **Windows** - ffmpeg's ``dshow`` input needs the device *name*, and system
  audio only exists if a loopback device was installed (VB-Cable, "Stereo
  Mix", VoiceMeeter). Device names are also cut at 31 characters, so the
  listing returns dshow's own *alternative name* and capture uses that.
* **Linux** - PulseAudio/PipeWire source names, where ``<sink>.monitor`` is the
  system sound. ``@DEFAULT_MONITOR@`` follows the default output.
* **macOS** - ``avfoundation`` takes a device *index*; BlackHole/Loopback are
  the loopback devices.

The panel offers the list from :func:`list_audio_devices_cached`, and capture
calls :func:`choose_audio_device`, so a shipped build needs no file edits: it
finds the best device on the machine it runs on, and says why nothing works
when there is really no loopback device to capture.
"""

from __future__ import annotations

import platform
import re
import subprocess
import time
from dataclasses import dataclass

from app.core.errors import MediaError
from app.logging_conf import get_logger
from app.media.binaries import resolve_ffmpeg

log = get_logger(__name__)

_LIST_TIMEOUT_S = 8.0
# The panel and capture both ask; devices rarely change, so a short cache keeps
# a Start stream from paying for an extra ffmpeg run.
_CACHE_TTL_S = 15.0

# Device names that mean "the sound this PC is playing" on Windows and macOS.
_LOOPBACK_HINTS = (
    "stereo mix",
    "what u hear",
    "vb-audio",
    "vb-cable",
    "cable output",
    "voicemeeter",
    "virtual audio",
    "blackhole",
    "loopback",
    "soundflower",
)

@dataclass(frozen=True, slots=True)
class AudioDevice:
    """One selectable input. ``name`` is what the panel stores."""

    name: str
    label: str
    loopback: bool = False
    # dshow's untruncated name; what ffmpeg is given when it is known.
    alternate: str | None = None

    @property
    def capture_name(self) -> str:
        return self.alternate or self.name


# --- parsers (pure functions: the tests feed them real ffmpeg output) --------
_DSHOW_DEVICE = re.compile(r'^\[[^\]]*\]\s+"([^"]+)"\s+\((audio|video)\)')
_DSHOW_ALT = re.compile(r'^\[[^\]]*\]\s+Alternative name "([^"]+)"')
_AVF_DEVICE = re.compile(r"^\[[^\]]*\]\s+\[(\d+)\]\s+(.+?)\s*$")


def parse_dshow_devices(text: str) -> list[AudioDevice]:
    """Audio devices from ``ffmpeg -list_devices true -f dshow -i dummy``."""
    devices: list[dict[str, object]] = []
    current: dict[str, object] | None = None
    for line in text.splitlines():
        match = _DSHOW_DEVICE.match(line)
        if match:
            name, kind = match.group(1), match.group(2)
            current = None
            if kind == "audio":
                current = {"name": name, "alternate": None}
                devices.append(current)
            continue
        alt = _DSHOW_ALT.match(line)
        if alt and current is not None:
            current["alternate"] = alt.group(1)

    result: list[AudioDevice] = []
    for entry in devices:
        name = str(entry["name"])
        alternate = entry["alternate"]
        result.append(
            AudioDevice(
                name=name,
                label=name,
                loopback=_looks_like_loopback(name),
                alternate=str(alternate) if alternate else None,
            )
        )
    return result


def parse_pulse_sources(text: str, separator: str = "\t") -> list[AudioDevice]:
    """Sources from ``pactl list short sources`` (index, name, driver, ...)."""
    devices: list[AudioDevice] = []
    for line in text.splitlines():
        parts = line.split(separator)
        if len(parts) < 2:
            continue
        name = parts[1].strip()
        if not name:
            continue
        devices.append(
            AudioDevice(
                name=name,
                label=name,
                loopback=name.endswith(".monitor"),
            )
        )
    return devices


def parse_avfoundation_devices(text: str) -> list[AudioDevice]:
    """Audio devices from ``ffmpeg -f avfoundation -list_devices true -i ""``."""
    devices: list[AudioDevice] = []
    in_audio = False
    for line in text.splitlines():
        if "AVFoundation audio devices" in line:
            in_audio = True
            continue
        if "AVFoundation video devices" in line:
            in_audio = False
            continue
        if not in_audio:
            continue
        match = _AVF_DEVICE.match(line)
        if not match:
            continue
        index, name = match.group(1), match.group(2)
        devices.append(
            AudioDevice(
                name=index,
                label=f"{index}: {name}",
                loopback=_looks_like_loopback(name),
            )
        )
    return devices


def _looks_like_loopback(name: str) -> bool:
    lowered = name.lower()
    return any(hint in lowered for hint in _LOOPBACK_HINTS)


# --- probing ---------------------------------------------------------------
def _run(cmd: list[str]) -> str:
    """Run a device listing; ffmpeg exits non-zero on purpose, so read stderr."""
    try:
        done = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=_LIST_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.debug("audio device listing failed: %s", exc)
        return ""
    return (done.stderr or b"").decode("utf-8", "replace")


def list_audio_devices() -> list[AudioDevice]:
    """Every audio input this machine offers, empty when it cannot be listed."""
    system = platform.system()
    ffmpeg = resolve_ffmpeg()

    if system == "Windows":
        if not ffmpeg:
            return []
        return parse_dshow_devices(
            _run([ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"])
        )

    if system == "Darwin":
        if not ffmpeg:
            return []
        return parse_avfoundation_devices(
            _run([ffmpeg, "-hide_banner", "-f", "avfoundation", "-list_devices", "true", "-i", ""])
        )

    # Linux: pactl is what the README tells people to use, and it exists with
    # both PulseAudio and PipeWire's pulse server.
    try:
        done = subprocess.run(
            ["pactl", "list", "short", "sources"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=_LIST_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    return parse_pulse_sources((done.stdout or b"").decode("utf-8", "replace"))


_cache: tuple[float, list[AudioDevice]] | None = None


def list_audio_devices_cached(*, refresh: bool = False) -> list[AudioDevice]:
    global _cache
    now = time.monotonic()
    if not refresh and _cache is not None and now - _cache[0] < _CACHE_TTL_S:
        return list(_cache[1])
    devices = list_audio_devices()
    _cache = (now, devices)
    return list(devices)


def forget_cached_devices() -> None:
    """Drop the cache (tests, and after the panel's Refresh button)."""
    global _cache
    _cache = None


# --- choosing --------------------------------------------------------------
def _find(devices: list[AudioDevice], wanted: str) -> AudioDevice | None:
    lowered = wanted.lower()
    for device in devices:
        if device.name == wanted or device.capture_name == wanted:
            return device
    for device in devices:
        if device.name.lower() == lowered or (device.alternate or "").lower() == lowered:
            return device
    return None


def _no_loopback_message(devices: list[AudioDevice]) -> str:
    names = ", ".join(device.name for device in devices[:4]) or "none"
    if platform.system() == "Windows":
        return (
            "no loopback audio device found, so system sound cannot be captured; "
            "install VB-Cable or enable 'Stereo Mix' in the Windows sound settings. "
            f"Audio inputs seen: {names}. The video still streams."
        )
    return (
        "no loopback audio device found, so system sound cannot be captured; "
        f"install a virtual audio device. Audio inputs seen: {names}. "
        "The video still streams."
    )


def choose_audio_device(requested: str) -> AudioDevice:
    """The device to capture from, or :class:`MediaError` with the reason.

    ``requested`` is the saved panel value (or ``AUDIO_SOURCE`` from ``.env``).
    A name this machine does not have - the shipped Linux default on Windows is
    the common case - is replaced by a loopback device when one exists.
    """
    wanted = (requested or "").strip()
    if wanted.lower().startswith("audio="):
        wanted = wanted[6:].strip()

    if platform.system() == "Linux":
        # PulseAudio resolves these itself; probing would only add latency, and
        # pactl is not required for a stream to work.
        source = wanted or "@DEFAULT_MONITOR@"
        return AudioDevice(
            name=source,
            label=source,
            loopback=source.endswith(".monitor") or source == "@DEFAULT_MONITOR@",
        )

    devices = list_audio_devices_cached()
    if not devices:
        raise MediaError(
            "no audio input devices were found on this machine; audio is off and the video still streams"
        )

    if wanted:
        match = _find(devices, wanted)
        if match is not None:
            return match
        log.info("audio device %r is not on this machine; choosing one automatically", wanted)

    loopback = [device for device in devices if device.loopback]
    if loopback:
        if wanted:
            log.info("using the loopback device %r for system sound", loopback[0].name)
        return loopback[0]

    raise MediaError(_no_loopback_message(devices))
