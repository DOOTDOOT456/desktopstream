"""Network settings from the in-app panel: listening address and ICE/TURN.

The ICE box is free text typed by the broadcaster, so the parser is the part
that must not misread a line: a typo has to come back as a readable message
instead of a viewer that silently cannot connect.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from app.models.schemas import SettingsUpdate
from app.settings import (
    AppConfig,
    EnvSettings,
    Settings,
    ice_servers_text,
    parse_ice_servers,
)


def _settings(ice_servers: list[dict]) -> Settings:
    return Settings(
        app=AppConfig.model_validate({"webrtc": {"ice_servers": ice_servers}}),
        env=EnvSettings(),
        config_path=Path("config.yaml"),
    )


def test_plain_stun_line() -> None:
    assert parse_ice_servers("stun:stun.l.google.com:19302") == [
        {"urls": ["stun:stun.l.google.com:19302"]}
    ]


def test_credentials_and_several_urls() -> None:
    servers = parse_ice_servers(
        "turn:turn.example.com:3478?transport=udp,turns:turn.example.com:5349 coturn s3cret"
    )
    assert servers == [
        {
            "urls": [
                "turn:turn.example.com:3478?transport=udp",
                "turns:turn.example.com:5349",
            ],
            "username": "coturn",
            "credential": "s3cret",
        }
    ]


def test_pipe_separator_is_tolerated() -> None:
    servers = parse_ice_servers("turn:turn.example.com:3478|coturn|s3cret")
    assert servers[0]["username"] == "coturn"
    assert servers[0]["credential"] == "s3cret"


def test_comments_and_blank_lines_are_ignored() -> None:
    text = "\n# our coturn box\nstun:stun.example.com:3478\n\n"
    assert parse_ice_servers(text) == [{"urls": ["stun:stun.example.com:3478"]}]


def test_empty_box_means_no_ice_servers() -> None:
    assert parse_ice_servers("   \n\n") == []


@pytest.mark.parametrize(
    "text",
    [
        "example.com:3478",  # no scheme
        "http://turn.example.com",  # wrong scheme
        "stun:",  # no address
        "stun:a stun:b user pass extra",  # too many fields
        "\n".join(f"stun:host{i}:3478" for i in range(11)),  # too many servers
    ],
)
def test_bad_input_is_rejected(text: str) -> None:
    with pytest.raises(ValueError):
        parse_ice_servers(text)


def test_parse_reports_the_line_number() -> None:
    with pytest.raises(ValueError, match="line 2"):
        parse_ice_servers("stun:stun.example.com:3478\nnope")


def test_text_round_trips_through_the_parser() -> None:
    servers = [
        {"urls": ["stun:stun.l.google.com:19302"]},
        {
            "urls": ["turn:turn.example.com:3478", "turns:turn.example.com:5349"],
            "username": "coturn",
            "credential": "s3cret",
        },
    ]
    text = ice_servers_text(_settings(servers))
    assert parse_ice_servers(text) == servers


def test_update_maps_host_and_port_into_the_server_section() -> None:
    update = SettingsUpdate(host="127.0.0.1", port=9000)
    assert update.changes() == {"server": {"host": "127.0.0.1", "port": 9000}}


def test_blank_host_means_every_interface() -> None:
    assert SettingsUpdate(host="  ").changes() == {"server": {"host": "0.0.0.0"}}


@pytest.mark.parametrize("host", ["not a host!", "8000<script>", "a/b"])
def test_bad_host_is_rejected(host: str) -> None:
    with pytest.raises(ValidationError):
        SettingsUpdate(host=host)


@pytest.mark.parametrize("port", [0, 65_536, -1])
def test_port_out_of_range_is_rejected(port: int) -> None:
    with pytest.raises(ValidationError):
        SettingsUpdate(port=port)


def test_ice_text_alone_is_not_a_config_change() -> None:
    """The route parses the box itself; ``changes`` must not invent a config key."""
    assert SettingsUpdate(ice_servers_text="stun:stun.example.com:3478").changes() == {}
