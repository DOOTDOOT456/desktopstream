"""Authentication primitives: password hashing and JWT issue/verify.

Passwords use ``hashlib.scrypt`` from the standard library (memory-hard,
no native build step to deploy). Tokens are short-lived HS256 JWTs with an
explicit ``typ`` claim so an access token can never be replayed as a refresh
token. Verification always pins issuer + audience + algorithm; ``none`` and
algorithm-confusion attacks are rejected by construction.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from typing import Any, Literal

import jwt

from app.core.errors import AuthenticationError

TokenType = Literal["access", "refresh"]

# scrypt parameters: 2^14 blocks is ~16 MB per hash, fine for interactive login.
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_DKLEN = 32


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


# -----------------------------------------------------------------------------
# Passwords
# -----------------------------------------------------------------------------
def hash_password(password: str) -> str:
    """Return ``scrypt$N$r$p$salt$hash`` (self-describing, upgrade-friendly)."""
    if not password:
        raise ValueError("password must not be empty")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"), salt=salt, n=_SCRYPT_N, r=_SCRYPT_R, p=_SCRYPT_P, dklen=_DKLEN
    )
    return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64encode(salt)}${_b64encode(digest)}"


def verify_password(password: str, stored: str) -> bool:
    """Constant-time verification. Returns False for any malformed hash."""
    try:
        scheme, n, r, p, salt_b64, hash_b64 = stored.split("$")
        if scheme != "scrypt":
            return False
        expected = _b64decode(hash_b64)
        candidate = hashlib.scrypt(
            password.encode("utf-8"),
            salt=_b64decode(salt_b64),
            n=int(n),
            r=int(r),
            p=int(p),
            dklen=len(expected),
        )
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(candidate, expected)


# -----------------------------------------------------------------------------
# JWT
# -----------------------------------------------------------------------------
def create_token(
    *,
    subject: str,
    token_type: TokenType,
    secret: str,
    issuer: str,
    audience: str,
    ttl_seconds: int,
    algorithm: str = "HS256",
    extra_claims: dict[str, Any] | None = None,
) -> str:
    now = int(time.time())
    payload: dict[str, Any] = {
        "sub": subject,
        "typ": token_type,
        "iss": issuer,
        "aud": audience,
        "iat": now,
        "nbf": now,
        "exp": now + ttl_seconds,
        "jti": secrets.token_urlsafe(12),
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, secret, algorithm=algorithm)


def decode_token(
    token: str,
    *,
    secret: str,
    issuer: str,
    audience: str,
    expected_type: TokenType,
    algorithm: str = "HS256",
    leeway_seconds: int = 5,
) -> dict[str, Any]:
    """Validate signature, expiry, issuer, audience and token type."""
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            secret,
            algorithms=[algorithm],  # pinned: prevents alg confusion / "none"
            issuer=issuer,
            audience=audience,
            leeway=leeway_seconds,
            options={"require": ["exp", "sub", "typ", "iss", "aud"]},
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthenticationError("token expired") from exc
    except jwt.InvalidTokenError as exc:
        raise AuthenticationError("invalid token") from exc

    if claims.get("typ") != expected_type:
        raise AuthenticationError("wrong token type")

    return claims
