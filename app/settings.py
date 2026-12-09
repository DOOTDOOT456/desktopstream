"""Layered configuration.

Two sources, deliberately separated:

* ``config/config.yaml`` - tunables an operator edits (resolution, bitrate, TURN
  servers, viewer policy). Reviewed and versioned with the code.
* environment variables - secrets and per-host overrides (signing key,
  passwords, capture device). Never committed; see ``.env.example``.

``Settings.load()`` merges both and validates them once at startup, so a typo in
the config file fails fast with a clear message instead of at first viewer.
"""

from __future__ import annotations

import os
import re
import secrets
import sys
from functools import lru_cache
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.logging_conf import get_logger

log = get_logger(__name__)

BASE_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = BASE_DIR / "config" / "config.yaml"

# The placeholder secret in EnvSettings. When it is still in use the app signs
# tokens with a generated one instead, so a fresh .exe works with no .env and
# nobody can forge a token with a secret that is written in the source.
DEV_SECRET = "dev-only-insecure-secret-change-me"
SECRET_FILENAME = "jwt_secret.txt"

# Settings saved from the running app (the in-app settings panel) land here and
# are layered over config.yaml at startup. The shipped config.yaml is never
# rewritten, so deleting this file restores the defaults.
RUNTIME_FILENAME = "runtime.yaml"


def default_runtime_path() -> Path:
    """Writable location for runtime overrides.

    A frozen build keeps it beside the executable (the app folder is the only
    place a user is guaranteed to be able to write); source runs keep it next to
    config.yaml.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / RUNTIME_FILENAME
    return DEFAULT_CONFIG_PATH.with_name(RUNTIME_FILENAME)


def load_or_create_secret(path: Path) -> str:
    """Read the generated signing key, or make one and keep it.

    Persisted next to ``runtime.yaml`` so a restart does not log everyone out,
    and so the app never depends on the insecure placeholder.
    """
    try:
        existing = path.read_text(encoding="utf-8").strip()
        if existing:
            return existing
    except OSError:
        pass

    secret = secrets.token_urlsafe(48)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(secret + "\n", encoding="utf-8")
        path.chmod(0o600)
    except OSError as exc:  # read-only folder: still run, just not persistent
        log.warning("could not save the generated signing key (%s): %s", path, exc)
        return secret
    log.info("generated a signing key and saved it to %s", path)
    return secret


# -----------------------------------------------------------------------------
# YAML sections
# -----------------------------------------------------------------------------
class ServerConfig(BaseModel):
    # Editable from the in-app Settings panel; a change needs a restart because
    # the listening socket is opened once, at startup.
    host: str = "0.0.0.0"
    port: int = Field(default=8000, ge=1, le=65535)
    log_level: str = "INFO"
    cors_origins: list[str] = Field(default_factory=lambda: ["*"])


class VideoConfig(BaseModel):
    width: int = 1920
    height: int = 1080
    fps: int = 60
    bitrate_kbps: int = 8000
    max_bitrate_kbps: int = 20000
    # auto = first usable hardware encoder (NVENC, Quick Sync, AMF), else raw.
    capture_backend: Literal["auto", "raw", "nvenc", "qsv", "amf"] = "auto"
    # Region grabbed from the display, e.g. "3840x2160". Empty = width x height.
    capture_size: str | None = None
    capture_mouse: bool = True
    keyframe_interval_s: int = 2
    nvenc_preset: Literal["p1", "p2", "p3", "p4", "p5", "p6", "p7"] = "p1"
    allow_software_fallback: bool = True

    @field_validator("width", "height")
    @classmethod
    def _even(cls, value: int) -> int:
        """H.264 requires even dimensions; silently round down instead of failing."""
        if value < 320:
            raise ValueError("video dimensions must be >= 320px")
        return value - (value % 2)

    @field_validator("fps")
    @classmethod
    def _sane_fps(cls, value: int) -> int:
        if not 1 <= value <= 144:
            raise ValueError("fps must be between 1 and 144")
        return value

    @field_validator("capture_size")
    @classmethod
    def _region(cls, value: str | None) -> str | None:
        """Empty means \"width x height\"; otherwise it must be a WxH region."""
        if value is None or not value.strip():
            return None
        region = value.strip()
        if not re.fullmatch(r"\d{2,5}x\d{2,5}", region):
            raise ValueError('capture_size must look like "3840x2160"')
        return region


class AudioConfig(BaseModel):
    enabled: bool = True
    sample_rate: Literal[48000, 44100] = 48000
    channels: int = 2
    bitrate_kbps: int = 128
    capture_backend: Literal["pcm", "opus"] = "pcm"
    # Capture device / source, editable from the settings panel. Empty means
    # "use AUDIO_SOURCE from .env", so a fresh install keeps working untouched.
    source: str = ""

    @field_validator("source")
    @classmethod
    def _clean_source(cls, value: str) -> str:
        return value.strip()[:512]


class RecordingConfig(BaseModel):
    """The Record button. Video only - the live stream always stays H.264.

    ``auto`` records AV1 when this machine has a hardware AV1 encoder, else
    H.264; ``av1`` also accepts a (slow) software AV1 encoder when asked for by
    name. Nothing here can make recording fail on a machine without AV1.
    """

    codec: Literal["auto", "h264", "av1"] = "auto"
    # mkv survives a crash (a killed mp4 is unplayable); mp4 plays everywhere.
    container: Literal["mkv", "mp4"] = "mkv"
    # Empty = a "recordings" folder next to config.yaml / the executable.
    directory: str = ""
    bitrate_kbps: int = 8000

    @field_validator("bitrate_kbps")
    @classmethod
    def _sane_bitrate(cls, value: int) -> int:
        if not 200 <= value <= 100_000:
            raise ValueError("recording bitrate must be between 200 and 100000 kbps")
        return value


class IceServerConfig(BaseModel):
    urls: list[str]
    username: str | None = None
    credential: str | None = None


class WebRTCConfig(BaseModel):
    ice_servers: list[IceServerConfig] = Field(default_factory=list)
    max_viewers: int = 20
    video_codecs: list[str] = Field(default_factory=lambda: ["H264", "VP8"])
    viewer_policy: Literal["friends", "authenticated"] = "friends"


class RateLimitConfig(BaseModel):
    signaling_per_minute: int = 180
    burst: int = 60
    login_per_minute: int = 10
    burst_login: int = 5


class SecurityConfig(BaseModel):
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    access_token_ttl_s: int = 900
    refresh_token_ttl_s: int = 86400
    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)


class ChatConfig(BaseModel):
    websocket_enabled: bool = True
    history_size: int = 200


class DeployConfig(BaseModel):
    public_url: str = ""


class AppConfig(BaseModel):
    """Everything that comes from the YAML file."""

    server: ServerConfig = Field(default_factory=ServerConfig)
    video: VideoConfig = Field(default_factory=VideoConfig)
    audio: AudioConfig = Field(default_factory=AudioConfig)
    recording: RecordingConfig = Field(default_factory=RecordingConfig)
    webrtc: WebRTCConfig = Field(default_factory=WebRTCConfig)
    security: SecurityConfig = Field(default_factory=SecurityConfig)
    chat: ChatConfig = Field(default_factory=ChatConfig)
    deploy: DeployConfig = Field(default_factory=DeployConfig)


# -----------------------------------------------------------------------------
# Environment (secrets / host specific)
# -----------------------------------------------------------------------------
class EnvSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env",),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    config_file: str = str(DEFAULT_CONFIG_PATH)

    jwt_secret: SecretStr = SecretStr(DEV_SECRET)
    jwt_issuer: str = "desktopstream"
    jwt_audience: str = "desktopstream-client"

    admin_username: str = "admin"
    admin_password: SecretStr = SecretStr("admin")
    demo_users: str = ""
    stream_owner: str = "admin"

    audio_source: str = "@DEFAULT_MONITOR@"
    display: str = ":0"

    # Capture backend override, so a frozen build (.exe, configured from .env
    # alone) can switch GPU encoding on or off without editing config.yaml.
    # Empty = take ``video.capture_backend`` from the YAML file.
    video_backend: Literal["", "auto", "raw", "nvenc", "qsv", "amf"] = ""

    # Where the in-app settings panel persists changes. Empty = derived from the
    # config location (see default_runtime_path).
    runtime_config: str = ""

    log_level: str | None = None
    host: str | None = None
    port: int | None = None

    # AWS-style override is handy in containers: point at a mounted config.
    def resolved_config_path(self) -> Path:
        return Path(self.config_file).expanduser().resolve()


class Settings(BaseModel):
    """Validated, merged application settings (injected everywhere)."""

    app: AppConfig
    env: EnvSettings
    config_path: Path
    runtime_path: Path = Field(default_factory=default_runtime_path)
    # The backend that is really running, resolved once at startup from the
    # requested backend and this machine's probed capabilities.
    active_backend: str = "raw"

    # -- convenience accessors -------------------------------------------------
    @property
    def video(self) -> VideoConfig:
        return self.app.video

    @property
    def audio(self) -> AudioConfig:
        return self.app.audio

    @property
    def recording(self) -> RecordingConfig:
        return self.app.recording

    @property
    def recording_dir(self) -> Path:
        """Folder the Record button writes into (created on first use)."""
        raw = self.app.recording.directory.strip()
        if raw:
            return Path(raw).expanduser().resolve()
        return self.runtime_path.parent / "recordings"

    @property
    def webrtc(self) -> WebRTCConfig:
        return self.app.webrtc

    @property
    def security(self) -> SecurityConfig:
        return self.app.security

    @property
    def jwt_secret(self) -> str:
        return self.env.jwt_secret.get_secret_value()

    @property
    def stream_owner_username(self) -> str:
        return self.env.stream_owner

    @property
    def requested_video_backend(self) -> str:
        """Backend asked for: the env override if set, else the YAML value."""
        return self.env.video_backend or self.app.video.capture_backend

    def set_active_backend(self, backend: str) -> None:
        """Record the backend that actually runs, so capture and logs agree.

        Takes the output of ``app.media.encoder.resolve_capture_backend``; the
        requested value (auto/raw/nvenc/qsv/amf) stays in the config untouched so
        the settings panel keeps showing what the user asked for.
        """
        if backend not in ("nvenc", "qsv", "amf", "raw"):
            backend = "raw"
        self.active_backend = backend

    @property
    def audio_source(self) -> str:
        """Audio device to capture: the panel's value, else ``AUDIO_SOURCE``.

        Unlike host/port the saved value wins over .env, because otherwise the
        shipped ``AUDIO_SOURCE=@DEFAULT_MONITOR@`` would make the panel unusable.
        """
        return self.app.audio.source.strip() or self.env.audio_source

    @property
    def host(self) -> str:
        return self.env.host or self.app.server.host

    @property
    def port(self) -> int:
        return int(self.env.port or self.app.server.port)

    @property
    def log_level(self) -> str:
        return (self.env.log_level or self.app.server.log_level).upper()

    @property
    def demo_credentials(self) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        for chunk in self.env.demo_users.split(","):
            if ":" in chunk:
                user, _, password = chunk.partition(":")
                if user.strip():
                    pairs.append((user.strip(), password))
        return pairs

    @classmethod
    def load(cls, config_path: str | os.PathLike[str] | None = None) -> Settings:
        env = EnvSettings()
        path = Path(config_path).expanduser().resolve() if config_path else env.resolved_config_path()

        base = _read_yaml(path)
        if not path.exists() and config_path is not None:
            raise FileNotFoundError(f"config file not found: {path}")

        if env.runtime_config:
            runtime_path = Path(env.runtime_config).expanduser().resolve()
        elif config_path is None:
            runtime_path = default_runtime_path()
        else:
            runtime_path = path.with_name(RUNTIME_FILENAME)

        # No .env, no JWT_SECRET: sign with a key generated once and kept beside
        # runtime.yaml. Editing files is never required to run the app.
        if env.jwt_secret.get_secret_value() == DEV_SECRET:
            env.jwt_secret = SecretStr(
                load_or_create_secret(runtime_path.with_name(SECRET_FILENAME))
            )

        overrides = _read_yaml(runtime_path) if runtime_path.exists() else {}
        merged = _deep_merge(base, overrides) if overrides else base
        return cls(
            app=AppConfig.model_validate(merged),
            env=env,
            config_path=path,
            runtime_path=runtime_path,
        )

    def save_runtime(self, changes: dict[str, Any]) -> None:
        """Merge ``changes`` into runtime.yaml and apply them to this instance.

        Revalidates the whole merged configuration, so the in-app panel is held
        to exactly the rules startup uses. The write is atomic: a crash mid-save
        leaves the previous file intact.
        """
        base = _read_yaml(self.config_path)
        overrides = _deep_merge(_read_yaml(self.runtime_path), changes)
        self.app = AppConfig.model_validate(_deep_merge(base, overrides))

        self.runtime_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.runtime_path.with_name(self.runtime_path.name + ".tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            yaml.safe_dump(overrides, handle, sort_keys=False)
        tmp.replace(self.runtime_path)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide singleton. Tests call ``get_settings.cache_clear()``."""
    return Settings.load()


def _read_yaml(path: Path) -> dict[str, Any]:
    """Read a YAML mapping, tolerating a missing file."""
    if not path.exists():
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a mapping at the top level")
    return data


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Recursive dict merge: ``override`` wins, untouched keys survive."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


# ICE addresses a viewer may be told to use. ``stun:`` is enough on a LAN or a
# friendly NAT; ``turn:`` relays through your own server when one side is behind
# a symmetric NAT or a firewall.
ICE_SCHEMES = ("stun", "stuns", "turn", "turns")
MAX_ICE_SERVERS = 10


def parse_ice_servers(text: str) -> list[dict[str, Any]]:
    """Parse the panel's ICE box: one server per line.

        stun:stun.l.google.com:19302
        turn:turn.example.com:3478?transport=udp|coturn-user|coturn-pass

    Whitespace separates the address, the username and the password; several
    addresses for one server are comma separated. Blank lines and ``#`` comments
    are ignored. An empty box means no ICE servers at all (LAN only).
    """
    servers: list[dict[str, Any]] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.replace("|", " ").split()
        if len(parts) > 3:
            raise ValueError(
                f'line {number}: expected "address [username password]"'
            )
        urls = [url.strip() for url in parts[0].split(",") if url.strip()]
        if not urls:
            raise ValueError(f"line {number}: no address given")
        for url in urls:
            scheme, _, rest = url.partition(":")
            if scheme.lower() not in ICE_SCHEMES or not rest:
                raise ValueError(
                    f'line {number}: "{url}" must start with stun:, stuns:, '
                    "turn: or turns:"
                )
            if len(url) > 512:
                raise ValueError(f"line {number}: address is too long")
        entry: dict[str, Any] = {"urls": urls}
        if len(parts) >= 2:
            entry["username"] = parts[1][:128]
        if len(parts) == 3:
            entry["credential"] = parts[2][:128]
        servers.append(entry)
    if len(servers) > MAX_ICE_SERVERS:
        raise ValueError(f"at most {MAX_ICE_SERVERS} ICE servers")
    return servers


def ice_servers_text(settings: Settings) -> str:
    """The editable form of the configured ICE servers (round-trips through
    ``parse_ice_servers`` so the panel always shows what is really in use)."""
    lines: list[str] = []
    for server in settings.webrtc.ice_servers:
        line = ",".join(server.urls)
        if server.username:
            line += f" {server.username}"
            if server.credential:
                line += f" {server.credential}"
        lines.append(line)
    return "\n".join(lines)


def ice_server_dicts(settings: Settings) -> list[dict[str, Any]]:
    """Browser-shaped ``RTCIceServer`` list (credentials resolved here)."""
    servers: list[dict[str, Any]] = []
    for server in settings.webrtc.ice_servers:
        entry: dict[str, Any] = {"urls": list(server.urls)}
        if server.username:
            entry["username"] = server.username
        if server.credential:
            entry["credential"] = server.credential
        servers.append(entry)
    return servers
