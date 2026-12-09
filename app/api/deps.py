"""Dependency injection for routes.

Everything a route needs arrives through ``Depends``: the ``AppState`` container,
the authenticated user, and the rate limiter. No route reaches for a global, so
swapping the user store or the broadcast manager in a test is a constructor
argument, not a monkeypatch.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from starlette.requests import HTTPConnection

from app.core.errors import AuthenticationError, PermissionDenied
from app.core.security import decode_token
from app.services.users import User
from app.settings import Settings
from app.state import AppState

# auto_error=False: we raise our own typed error so the envelope stays uniform.
_bearer = HTTPBearer(auto_error=False)


def get_state(connection: HTTPConnection) -> AppState:
    """Works for both HTTP routes and the WebSocket handshake.

    Starlette injects ``HTTPConnection`` (the base of Request and WebSocket), so
    one dependency serves both transports instead of duplicating the wiring.
    """
    return connection.app.state.services  # type: ignore[no-any-return]


def get_settings_dep(state: Annotated[AppState, Depends(get_state)]) -> Settings:
    return state.settings


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    state: Annotated[AppState, Depends(get_state)],
) -> User:
    if credentials is None or not credentials.credentials:
        raise AuthenticationError("missing bearer token")
    return await authenticate_token(state, credentials.credentials)


async def authenticate_token(state: AppState, token: str) -> User:
    """Shared by the HTTP dependency and the WebSocket handshake."""
    settings = state.settings
    claims = decode_token(
        token,
        secret=settings.jwt_secret,
        issuer=settings.env.jwt_issuer,
        audience=settings.env.jwt_audience,
        expected_type="access",
        algorithm=settings.security.jwt_algorithm,
    )
    user = state.users.get(str(claims.get("sub")))
    if user is None:
        raise AuthenticationError("unknown subject")
    return user


async def require_broadcaster(
    user: Annotated[User, Depends(get_current_user)],
    state: Annotated[AppState, Depends(get_state)],
) -> User:
    """Only the stream owner may drive capture or moderate globally."""
    if user.id != state.owner_id:
        raise PermissionDenied("only the stream owner may do that")
    return user


async def signaling_limit(
    user: Annotated[User, Depends(get_current_user)],
    state: Annotated[AppState, Depends(get_state)],
) -> None:
    """Token bucket on the viewer: SDP and ICE endpoints are the hot path."""
    await state.signaling_limiter.acquire(f"user:{user.id}")


CurrentUser = Annotated[User, Depends(get_current_user)]
OwnerUser = Annotated[User, Depends(require_broadcaster)]
StateDep = Annotated[AppState, Depends(get_state)]
SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
LimitedUser = Annotated[User, Depends(signaling_limit)]
