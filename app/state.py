"""Application services container (the composition root).

Built once during FastAPI startup and stored on ``app.state``. Routes receive it
through ``Depends`` so nothing reaches for a module-level global, and tests can
build an ``AppState`` with fakes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from app.core.hub import RealtimeHub
from app.core.presence import PresenceManager
from app.core.ratelimit import TokenBucketLimiter
from app.media.capture import DesktopCapture, SystemAudioCapture
from app.media.encoder import EncoderCapabilities
from app.media.fanout import FrameHub
from app.media.peers import BroadcastManager
from app.services.chat import ChatService
from app.services.friends import FriendService
from app.services.users import UserStore
from app.settings import Settings

if TYPE_CHECKING:  # pragma: no cover - import cycle guard for annotations only
    from app.media.recording import Recorder


@dataclass(slots=True)
class AppState:
    settings: Settings
    users: UserStore
    friends: FriendService
    chat: ChatService
    hub: RealtimeHub
    presence: PresenceManager
    broadcaster: BroadcastManager
    video_hub: FrameHub
    audio_hub: FrameHub
    capture: DesktopCapture | None = None
    audio_capture: SystemAudioCapture | None = None
    # The current (or most recent) recording, kept so the panel can show the
    # finished file's path and size after Stop.
    recorder: Recorder | None = None
    # Probed once at startup; read by the settings API and the health endpoint.
    capabilities: EncoderCapabilities | None = None
    signaling_limiter: TokenBucketLimiter = field(default=None)  # type: ignore[assignment]
    login_limiter: TokenBucketLimiter = field(default=None)  # type: ignore[assignment]

    @property
    def owner_id(self) -> str:
        return self.users.broadcaster().id
