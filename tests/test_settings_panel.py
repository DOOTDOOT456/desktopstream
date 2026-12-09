"""Encoder / access / logging settings exposed on the in-app panel.

Each of these maps back to a YAML key the app already used, so the tests are
about the mapping and the validation - a value the panel accepts must be a value
startup would accept too.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.models.schemas import SettingsUpdate
from app.settings import AppConfig, EnvSettings, Settings


def _settings(env: EnvSettings | None = None) -> Settings:
    return Settings(
        app=AppConfig(),
        env=env or EnvSettings(_env_file=None),
        config_path=Path("config.yaml"),
    )


def test_nvenc_preset_maps_into_the_video_section() -> None:
    assert SettingsUpdate(nvenc_preset="p5").changes() == {"video": {"nvenc_preset": "p5"}}


@pytest.mark.parametrize("preset", ["p0", "p8", "fast", ""])
def test_bad_nvenc_preset_is_rejected(preset: str) -> None:
    with pytest.raises(ValidationError):
        SettingsUpdate(nvenc_preset=preset)


def test_viewer_policy_maps_into_the_webrtc_section() -> None:
    assert SettingsUpdate(viewer_policy="authenticated").changes() == {
        "webrtc": {"viewer_policy": "authenticated"}
    }


def test_viewer_policy_and_max_viewers_share_one_section() -> None:
    update = SettingsUpdate(viewer_policy="friends", max_viewers=5)
    assert update.changes() == {
        "webrtc": {"max_viewers": 5, "viewer_policy": "friends"}
    }


def test_unknown_viewer_policy_is_rejected() -> None:
    with pytest.raises(ValidationError):
        SettingsUpdate(viewer_policy="everyone")


def test_log_level_maps_into_the_server_section() -> None:
    assert SettingsUpdate(log_level="DEBUG").changes() == {
        "server": {"log_level": "DEBUG"}
    }


def test_log_level_must_be_a_known_name() -> None:
    with pytest.raises(ValidationError):
        SettingsUpdate(log_level="verbose")


def test_audio_device_maps_into_the_audio_section() -> None:
    update = SettingsUpdate(audio_source="alsa_output.pci-0000.monitor")
    assert update.changes() == {
        "audio": {"source": "alsa_output.pci-0000.monitor"}
    }


def test_blank_audio_device_falls_back_to_env() -> None:
    assert SettingsUpdate(audio_source="   ").changes() == {"audio": {"source": ""}}


def test_saved_audio_device_wins_over_env() -> None:
    settings = _settings(EnvSettings(_env_file=None, audio_source="@DEFAULT_MONITOR@"))
    assert settings.audio_source == "@DEFAULT_MONITOR@"
    settings.app.audio.source = "  alsa_output.hdmi.monitor "
    assert settings.audio_source == "alsa_output.hdmi.monitor"


def test_preferred_codec_is_put_first() -> None:
    assert SettingsUpdate(preferred_codec="VP8").changes() == {
        "webrtc": {"video_codecs": ["VP8", "H264"]}
    }
    assert SettingsUpdate(preferred_codec="H264").changes() == {
        "webrtc": {"video_codecs": ["H264", "VP8"]}
    }


def test_unknown_codec_is_rejected() -> None:
    with pytest.raises(ValidationError):
        SettingsUpdate(preferred_codec="AV1")


def test_rate_limits_map_into_the_security_section() -> None:
    update = SettingsUpdate(
        signaling_per_minute=240, signaling_burst=80, login_per_minute=5, login_burst=3
    )
    assert update.changes() == {
        "security": {
            "rate_limit": {
                "signaling_per_minute": 240,
                "burst": 80,
                "login_per_minute": 5,
                "burst_login": 3,
            }
        }
    }


def test_partial_rate_limit_change_keeps_the_rest() -> None:
    assert SettingsUpdate(login_per_minute=20).changes() == {
        "security": {"rate_limit": {"login_per_minute": 20}}
    }


@pytest.mark.parametrize(
    ("field", "value"),
    [("signaling_per_minute", 0), ("login_burst", -1), ("signaling_burst", 10_001)],
)
def test_out_of_range_rate_limit_is_rejected(field: str, value: int) -> None:
    with pytest.raises(ValidationError):
        SettingsUpdate(**{field: value})


def test_codec_preferences_are_ordered_and_filtered() -> None:
    from app.media.peers import video_codec_preferences

    h264_first = [codec.mimeType for codec in video_codec_preferences(["H264", "VP8"])]
    vp8_first = [codec.mimeType for codec in video_codec_preferences(["VP8"])]
    assert h264_first[0] == "video/H264"
    assert vp8_first[0] == "video/VP8"
    # An unknown name is skipped, not fatal.
    assert [codec.mimeType for codec in video_codec_preferences(["NOPE"])] == []


def test_saved_log_level_is_what_the_app_uses() -> None:
    settings = _settings()
    settings.app.server.log_level = "WARNING"
    assert settings.log_level == "WARNING"


def test_log_level_environment_override_wins() -> None:
    settings = _settings(EnvSettings(_env_file=None, log_level="debug"))
    settings.app.server.log_level = "ERROR"
    assert settings.log_level == "DEBUG"
