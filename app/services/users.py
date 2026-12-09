"""User store.

In-memory on purpose: this app ships as a single executable a person runs on
their own desktop, so a database file is unnecessary weight. The ``UserStore``
interface is what the rest of the app depends on - replace the two dicts with a
repository and everything else keeps working.

Passwords are hashed at seed time with scrypt, so even the bootstrap admin
password is never held in plaintext in the process.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Iterable

from app.core.security import hash_password, verify_password
from app.logging_conf import get_logger
from app.settings import Settings

log = get_logger(__name__)

# Stable namespace so a username always maps to the same id across restarts.
_ID_NAMESPACE = uuid.UUID("6f0f1c2a-2b1a-4b0e-9c3a-2f7f3a1d9b77")


@dataclass(slots=True)
class User:
    id: str
    username: str
    display_name: str
    password_hash: str

    def public(self) -> dict[str, str]:
        return {"id": self.id, "username": self.username, "display_name": self.display_name}


def _user_id_for(username: str) -> str:
    return str(uuid.uuid5(_ID_NAMESPACE, username.lower()))


class UserStore:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._by_id: dict[str, User] = {}
        self._by_username: dict[str, User] = {}
        self._seed()

    # -- seeding --------------------------------------------------------------
    def _seed(self) -> None:
        env = self._settings.env
        self.create(
            username=env.admin_username,
            password=env.admin_password.get_secret_value(),
            display_name="Stream Owner",
        )
        for username, password in self._settings.demo_credentials:
            if username not in self._by_username:
                self.create(username=username, password=password, display_name=username.title())

        if self._settings.jwt_secret.startswith("dev-only"):
            log.warning(
                "JWT_SECRET is the built-in development value - set a real secret before exposing this service"
            )

    def create(self, *, username: str, password: str, display_name: str | None = None) -> User:
        key = username.lower()
        if key in self._by_username:
            return self._by_username[key]
        user = User(
            id=_user_id_for(key),
            username=username,
            display_name=display_name or username,
            password_hash=hash_password(password),
        )
        self._by_id[user.id] = user
        self._by_username[key] = user
        return user

    # -- lookups --------------------------------------------------------------
    def get(self, user_id: str) -> User | None:
        return self._by_id.get(user_id)

    def get_by_username(self, username: str) -> User | None:
        return self._by_username.get(username.lower())

    def require(self, user_id: str) -> User:
        user = self.get(user_id)
        if user is None:
            # A valid signature for a deleted user must not grant access.
            from app.core.errors import AuthenticationError

            raise AuthenticationError("unknown subject")
        return user

    def all(self) -> Iterable[User]:
        return tuple(self._by_id.values())

    def broadcaster(self) -> User:
        """The account allowed to start/stop capture and moderate."""
        owner = self.get_by_username(self._settings.stream_owner_username)
        if owner is None:  # fall back to the admin seed if STREAM_OWNER is wrong
            owner = self.get_by_username(self._settings.env.admin_username)
        if owner is None:  # pragma: no cover - only if seeding was bypassed
            raise RuntimeError("no broadcaster account configured")
        return owner

    # -- auth -----------------------------------------------------------------
    def authenticate(self, username: str, password: str) -> User | None:
        user = self.get_by_username(username)
        if user is None:
            # Spend the same work on unknown users so timing does not leak
            # whether a username exists.
            verify_password(password, hash_password("timing-equaliser"))
            return None
        if not verify_password(password, user.password_hash):
            return None
        return user
