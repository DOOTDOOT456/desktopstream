"""Encoder backends and runtime settings.

Two things that must not regress:

* the backend resolver never picks an encoder this machine cannot drive, and
  never silently downgrades to raw when some hardware encoder *is* available;
* settings changed from the in-app panel land in ``runtime.yaml``, leave
  ``config.yaml`` untouched, and are revalidated on the way in.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from app.core.errors import MediaError
from app.media.encoder import (
    AV1_ENCODERS,
    BACKEND_ORDER,
    CAPTURE_BACKENDS,
    HARDWARE_BACKENDS,
    EncoderCapabilities,
    av1_recording_args,
    build_recording_command,
    choose_recording_encoder,
    hardware_video_args,
    resolve_capture_backend,
)
from app.models.schemas import SettingsUpdate
from app.settings import RecordingConfig, Settings, VideoConfig

ALL_GPU = {"nvenc": True, "qsv": True, "amf": True}
NO_GPU = {"nvenc": False, "qsv": False, "amf": False}


# -----------------------------------------------------------------------------
# Backend registry / resolver
# -----------------------------------------------------------------------------
def test_registry_covers_every_config_value() -> None:
    assert CAPTURE_BACKENDS == ("auto", "raw", *BACKEND_ORDER)
    assert set(BACKEND_ORDER) == set(HARDWARE_BACKENDS)


@pytest.mark.parametrize(
    ("available", "expected"),
    [
        (NO_GPU, "raw"),
        ({"nvenc": True}, "nvenc"),
        ({"qsv": True}, "qsv"),
        ({"amf": True}, "amf"),
        ({"amf": True, "qsv": True}, "qsv"),
        (ALL_GPU, "nvenc"),
    ],
)
def test_auto_picks_best_available(available: dict[str, bool], expected: str) -> None:
    assert resolve_capture_backend("auto", available) == expected


@pytest.mark.parametrize("requested", list(HARDWARE_BACKENDS))
def test_explicit_backend_is_honoured_when_available(requested: str) -> None:
    assert resolve_capture_backend(requested, {requested: True}) == requested


def test_explicit_backend_falls_back_to_other_hardware() -> None:
    """Asked for NVENC on an AMD machine: use AMF rather than throwing the GPU away."""
    assert resolve_capture_backend("nvenc", {"amf": True}) == "amf"


@pytest.mark.parametrize("requested", ["nvenc", "qsv", "amf"])
def test_explicit_backend_without_hardware_is_raw(requested: str) -> None:
    assert resolve_capture_backend(requested, NO_GPU) == "raw"


def test_raw_never_touches_hardware() -> None:
    assert resolve_capture_backend("raw", ALL_GPU) == "raw"


def test_each_backend_emits_its_own_encoder() -> None:
    cfg = VideoConfig()
    for key, spec in HARDWARE_BACKENDS.items():
        args = hardware_video_args(cfg, key)
        assert args[:2] == ["-c:v", spec.encoder]
        assert f"{cfg.bitrate_kbps}k" in args
        assert args[args.index("-g") + 1] == str(cfg.fps * cfg.keyframe_interval_s)


def test_capabilities_choose_prefers_hardware() -> None:
    caps = EncoderCapabilities("ffmpeg", "v", {"nvenc": False, "qsv": True, "amf": False})
    assert caps.choose() == "h264_qsv"
    assert EncoderCapabilities("ffmpeg", "v", NO_GPU).choose() == "libx264"
    with pytest.raises(Exception):
        EncoderCapabilities("ffmpeg", "v", NO_GPU).choose(allow_software=False)


def test_default_backend_is_auto() -> None:
    assert VideoConfig().capture_backend == "auto"


# -----------------------------------------------------------------------------
# Settings update -> runtime.yaml
# -----------------------------------------------------------------------------
def _write_config(tmp_path: Path, **video: object) -> Path:
    config = tmp_path / "config.yaml"
    config.write_text(
        yaml.safe_dump({"video": {"width": 1920, "height": 1080, "fps": 60, **video}}),
        encoding="utf-8",
    )
    return config


def test_settings_patch_groups_sections() -> None:
    changes = SettingsUpdate(
        width=1280, fps=30, capture_size="", max_viewers=5, audio_enabled=False
    ).changes()
    assert changes["video"] == {"width": 1280, "fps": 30, "capture_size": None}
    assert changes["webrtc"] == {"max_viewers": 5}
    assert changes["audio"] == {"enabled": False}


def test_settings_patch_rejects_out_of_range() -> None:
    with pytest.raises(ValidationError):
        SettingsUpdate(width=4)
    with pytest.raises(ValidationError):
        SettingsUpdate(capture_backend="vulkan")  # type: ignore[arg-type]


def test_save_runtime_persists_and_reloads(tmp_path) -> None:
    config = _write_config(tmp_path)
    settings = Settings.load(config)
    assert settings.runtime_path.name == "runtime.yaml"
    assert settings.video.fps == 60

    settings.save_runtime({"video": {"width": 1280, "fps": 30}, "webrtc": {"max_viewers": 3}})

    # Applied in memory...
    assert settings.video.width == 1280
    assert settings.video.fps == 30
    assert settings.webrtc.max_viewers == 3
    # ...written beside the config, with config.yaml untouched...
    written = yaml.safe_load(settings.runtime_path.read_text(encoding="utf-8"))
    assert written["video"]["fps"] == 30
    # config.yaml is never rewritten - deleting runtime.yaml reverts the change.
    assert yaml.safe_load(config.read_text(encoding="utf-8"))["video"]["fps"] == 60
    # ...and re-read on the next start.
    reloaded = Settings.load(config)
    assert reloaded.video.fps == 30
    assert reloaded.video.width == 1280
    assert reloaded.webrtc.max_viewers == 3


def test_save_runtime_rejects_invalid_merge(tmp_path) -> None:
    config = _write_config(tmp_path)
    settings = Settings.load(config)
    with pytest.raises(ValidationError):
        settings.save_runtime({"video": {"fps": 0}})
    assert not settings.runtime_path.exists()


def test_active_backend_accepts_only_real_backends(tmp_path) -> None:
    settings = Settings.load(_write_config(tmp_path))
    settings.set_active_backend("qsv")
    assert settings.active_backend == "qsv"
    settings.set_active_backend("auto")  # never stored unresolved
    assert settings.active_backend == "raw"


# -----------------------------------------------------------------------------
# Recording: AV1 for files, H.264 as the always-available default
# -----------------------------------------------------------------------------
def test_av1_registry_covers_every_vendor() -> None:
    assert set(AV1_ENCODERS) == set(HARDWARE_BACKENDS)


def test_auto_recording_uses_hardware_av1_when_present() -> None:
    caps = EncoderCapabilities(
        "ffmpeg", "v", ALL_GPU, av1={"nvenc": True, "qsv": True, "amf": False}
    )
    chosen = choose_recording_encoder(caps)
    assert (chosen.codec, chosen.encoder) == ("av1", "av1_nvenc")


def test_auto_recording_falls_back_to_h264_without_hardware_av1() -> None:
    """A machine that can only do software AV1 must still record on auto."""
    caps = EncoderCapabilities(
        "ffmpeg", "v", {"qsv": True}, av1=NO_GPU, av1_software="libsvtav1"
    )
    chosen = choose_recording_encoder(caps)
    assert (chosen.codec, chosen.encoder) == ("h264", "h264_qsv")


def test_explicit_av1_accepts_software_when_probed() -> None:
    caps = EncoderCapabilities(
        "ffmpeg", "v", NO_GPU, av1=NO_GPU, av1_software="libsvtav1"
    )
    chosen = choose_recording_encoder(caps, "av1")
    assert (chosen.codec, chosen.encoder) == ("av1", "libsvtav1")


def test_explicit_av1_without_any_av1_is_readable_error() -> None:
    caps = EncoderCapabilities("ffmpeg", "v", ALL_GPU, av1=NO_GPU)
    with pytest.raises(MediaError):
        choose_recording_encoder(caps, "av1")


def test_h264_recording_never_picks_av1() -> None:
    caps = EncoderCapabilities("ffmpeg", "v", NO_GPU, av1={"nvenc": True})
    assert choose_recording_encoder(caps, "h264").codec == "h264"


@pytest.mark.parametrize("encoder", ["av1_nvenc", "av1_qsv", "av1_amf", "libsvtav1"])
def test_av1_args_name_their_encoder(encoder: str) -> None:
    args = av1_recording_args(encoder, 6000)
    assert args[:2] == ["-c:v", encoder]
    assert "-pix_fmt" in args


def test_recording_command_reads_raw_frames_on_stdin(tmp_path) -> None:
    out = tmp_path / "take.mkv"
    cmd = build_recording_command(
        VideoConfig(),
        encoder="av1_nvenc",
        codec="av1",
        bitrate_kbps=6000,
        output=str(out),
    )
    assert cmd[cmd.index("-f") + 1] == "rawvideo"
    assert "pipe:0" in cmd
    # Wallclock timestamps keep a recording real-time when a frame is dropped.
    assert "-use_wallclock_as_timestamps" in cmd
    assert cmd[-2:] == ["matroska", str(out)]

    mp4 = build_recording_command(
        VideoConfig(),
        encoder="h264_nvenc",
        codec="h264",
        bitrate_kbps=6000,
        output="x.mp4",
        container="mp4",
    )
    assert mp4[-2] == "mp4"
    assert "-c:v" in mp4 and "libx264" not in mp4


def test_recording_settings_defaults_and_patch(tmp_path) -> None:
    assert RecordingConfig().codec == "auto"
    assert RecordingConfig().container == "mkv"
    assert Settings.load(_write_config(tmp_path)).recording_dir.name == "recordings"

    changes = SettingsUpdate(recording_codec="av1", recording_directory="").changes()
    assert changes["recording"] == {"codec": "av1", "directory": ""}
    with pytest.raises(ValidationError):
        SettingsUpdate(recording_codec="vp9")  # type: ignore[arg-type]
