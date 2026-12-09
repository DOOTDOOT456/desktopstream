"""Authentication endpoints.

Login is rate limited per client IP *and* per username so a single attacker
cannot rotate through either dimension cheaply. Failures return the same message
for "no such user" and "wrong password" - the account enumeration oracle is not
worth the nicer error text.
"""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.api.deps import CurrentUser, StateDep
from app.core.errors import AuthenticationError
from app.core.security import create_token, decode_token
from app.models.schemas import LoginRequest, RefreshRequest, TokenPair, UserOut

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _client_key(request: Request) -> str:
    # Trust X-Forwarded-For only when you actually run behind a proxy you
    # control; otherwise this header is attacker-controlled. See README.
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


async def _issue_tokens(state: StateDep, user_id: str, username: str) -> TokenPair:
    settings = state.settings
    access_ttl = settings.security.access_token_ttl_s
    refresh_ttl = settings.security.refresh_token_ttl_s
    common = {
        "secret": settings.jwt_secret,
        "issuer": settings.env.jwt_issuer,
        "audience": settings.env.jwt_audience,
        "algorithm": settings.security.jwt_algorithm,
        "extra_claims": {"username": username},
    }
    access = create_token(subject=user_id, token_type="access", ttl_seconds=access_ttl, **common)
    refresh = create_token(
        subject=user_id, token_type="refresh", ttl_seconds=refresh_ttl, **common
    )
    return TokenPair(access_token=access, refresh_token=refresh, expires_in=access_ttl)


@router.post("/login", response_model=TokenPair)
async def login(payload: LoginRequest, request: Request, state: StateDep) -> TokenPair:
    ip = _client_key(request)
    # Two buckets: IP stops one host hammering many accounts, username stops a
    # botnet hammering one account.
    await state.login_limiter.acquire(f"ip:{ip}")
    await state.login_limiter.acquire(f"user:{payload.username.lower()}")

    user = state.users.authenticate(payload.username, payload.password)
    if user is None:
        raise AuthenticationError("invalid username or password")

    await state.login_limiter.reset(f"user:{payload.username.lower()}")
    return await _issue_tokens(state, user.id, user.username)


@router.post("/refresh", response_model=TokenPair)
async def refresh(payload: RefreshRequest, state: StateDep) -> TokenPair:
    settings = state.settings
    claims = decode_token(
        payload.refresh_token,
        secret=settings.jwt_secret,
        issuer=settings.env.jwt_issuer,
        audience=settings.env.jwt_audience,
        expected_type="refresh",
        algorithm=settings.security.jwt_algorithm,
    )
    user = state.users.get(str(claims.get("sub")))
    if user is None:
        raise AuthenticationError("unknown subject")
    return await _issue_tokens(state, user.id, user.username)


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser, state: StateDep) -> UserOut:
    return UserOut(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        is_broadcaster=user.id == state.owner_id,
    )

