"""Audio device discovery, the "no file edits" defaults, and Windows arguments.

The parsers are fed real ffmpeg / pactl output, so a change in ffmpeg's wording
is caught here instead of on the streaming PC.
"""

from __future__ import annotations

import pytest

from app.core.errors import MediaError
from app.media import audio_devices, capture
from app.media.audio_devices import AudioDevice
from app.settings import AudioConfig, VideoConfig

DSHOW = """\
[dshow @ 000001] "Stereo Mix (Realtek(R) Audio)" (audio)
[dshow @ 000001]   Alternative name "@device_cm_{33D9A762}\\wave_{AAAA}"
[dshow @ 000001] DirectShow video devices (some may be both video and audio devices)
[dshow @ 000001]  "HD WebCam" (video)
[dshow @ 000001] DirectShow audio devices
[dshow @ 000001]  "Microphone (USB Audio)" (audio)
"""


def test_dshow_parsing_keeps_audio_only_and_flags_loopback() -> None:
    devices = audio_devices.parse_dshow_devices(DSHOW)

    assert [device.name for device in devices] == [
        "Stereo Mix (Realtek(R) Audio)",
        "Microphone (USB Audio)",
    ]
    assert devices[0].loopback is True
    assert devices[1].loopback is False
    # ffmpeg cuts device names at 31 characters, so capture uses its own name.
    assert devices[0].capture_name == "@device_cm_{33D9A762}\\wave_{AAAA}"


def test_pulse_sources_flag_monitors() -> None:
    text = (
        "0\talsa_output.pci-0000_00_1f.3.analog-stereo.monitor\tmodule-x11-pulse\ts16le\n"
        "1\talsa_input.usb-mic\tmodule-alsa\ts16le\n"
    )
    devices = audio_devices.parse_pulse_sources(text)

    assert [device.loopback for device in devices] == [True, False]
    assert devices[0].name.endswith(".monitor")


def test_avfoundation_parsing_uses_the_index() -> None:
    text = (
        "[AVFoundation indev @ 0x1] AVFoundation video devices:\n"
        "[AVFoundation indev @ 0x1] [0] FaceTime HD Camera\n"
        "[AVFoundation indev @ 0x1] AVFoundation audio devices:\n"
        "[AVFoundation indev @ 0x1] [1] BlackHole 2ch\n"
    )
    devices = audio_devices.parse_avfoundation_devices(text)

    assert len(devices) == 1
    assert devices[0].name == "1"
    assert devices[0].loopback is True


@pytest.fixture
def windows(monkeypatch: pytest.MonkeyPatch):
    """Pretend to be Windows with a fixed device list."""
    monkeypatch.setattr(audio_devices.platform, "system", lambda: "Windows")

    def use(devices: list[AudioDevice]) -> None:
        monkeypatch.setattr(audio_devices, "list_audio_devices_cached", lambda **_: devices)

    return use


def test_windows_replaces_the_linux_default_with_a_loopback(windows) -> None:
    windows(
        [
            AudioDevice("Microphone (USB Audio)", "Microphone (USB Audio)"),
            AudioDevice("Stereo Mix", "Stereo Mix", loopback=True),
        ]
    )

    chosen = audio_devices.choose_audio_device("@DEFAULT_MONITOR@")

    assert chosen.name == "Stereo Mix"


def test_windows_keeps_a_named_device_that_exists(windows) -> None:
    windows(
        [
            AudioDevice("Microphone (USB Audio)", "Microphone (USB Audio)"),
            AudioDevice("Stereo Mix", "Stereo Mix", loopback=True),
        ]
    )

    assert audio_devices.choose_audio_device("microphone (usb audio)").name == (
        "Microphone (USB Audio)"
    )


def test_windows_without_a_loopback_device_says_what_to_install(windows) -> None:
    windows([AudioDevice("Microphone (USB Audio)", "Microphone (USB Audio)")])

    with pytest.raises(MediaError) as raised:
        audio_devices.choose_audio_device("@DEFAULT_MONITOR@")

    assert "VB-Cable" in raised.value.message


def test_linux_keeps_the_pulse_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(audio_devices.platform, "system", lambda: "Linux")

    assert audio_devices.choose_audio_device("").name == "@DEFAULT_MONITOR@"
    assert audio_devices.choose_audio_device("alsa_output.hdmi.monitor").name == (
        "alsa_output.hdmi.monitor"
    )


def test_gdigrab_gets_the_capture_region(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 4K screen must be grabbed at the region, not scaled after the pipe."""
    monkeypatch.setattr(capture, "_IS_WINDOWS", True)

    args = capture.video_input_args(VideoConfig(capture_size="3840x2160"), ":0")

    assert args[:2] == ["-f", "gdigrab"]
    assert args[args.index("-video_size") + 1] == "3840x2160"
    assert args[args.index("-offset_x") + 1] == "0"
    assert args[-2:] == ["-i", "desktop"]


def test_gdigrab_without_a_region_keeps_the_whole_desktop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(capture, "_IS_WINDOWS", True)

    args = capture.video_input_args(VideoConfig(), ":0")

    assert "-video_size" not in args
    assert args[-2:] == ["-i", "desktop"]


def test_dshow_asks_for_a_short_audio_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(capture, "_IS_WINDOWS", True)

    args = capture.audio_input_args(AudioConfig(), "Stereo Mix")

    assert args == ["-f", "dshow", "-audio_buffer_size", "50", "-i", "audio=Stereo Mix"]


class _NeverStarts(capture._SupervisedFFmpeg):
    """Fails the way a missing device does, without spawning anything."""

    def build_command(self) -> list[str]:
        raise MediaError("no such device")

    def container_options(self) -> tuple[str, dict[str, str]]:
        return "rawvideo", {}

    def on_frame(self, frame: object) -> None:  # pragma: no cover - never called
        raise AssertionError("no frames arrive")


async def test_start_clears_a_previous_stop_and_error() -> None:
    """Start -> Stop -> Start used to leave the supervisor believing it stopped."""
    pipeline = _NeverStarts()
    pipeline._stopping = True
    pipeline.error = "old failure"

    with pytest.raises(MediaError):
        await pipeline.start()

    assert pipeline._stopping is False
    assert pipeline.error is None
    assert pipeline.restarts == 0
