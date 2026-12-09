"""Security-focused unit tests.

These are the checks worth automating: password storage, token scoping and the
rate limiter. Media tests need a GPU and a display, so they live behind manual
verification (see README "What to verify by hand") instead of CI.
"""

from __future__ import annotations

import time

import pytest

from app.core.errors import AuthenticationError, RateLimited
from app.core.ratelimit import TokenBucketLimiter
from app.core.security import create_token, decode_token, hash_password, verify_password

SECRET = "test-secret-value"
ISSUER = "desktopstream"
AUDIENCE = "desktopstream-client"


# -----------------------------------------------------------------------------
# Passwords
# -----------------------------------------------------------------------------
def test_password_roundtrip() -> None:
    stored = hash_password("correct horse battery staple")
    assert stored.startswith("scrypt$")
    assert verify_password("correct horse battery staple", stored)
    assert not verify_password("wrong password", stored)


def test_password_salt_is_random() -> None:
    assert hash_password("same") != hash_password("same")


def test_malformed_hash_is_rejected_not_raised() -> None:
    assert not verify_password("anything", "not-a-hash")
    assert not verify_password("anything", "scrypt$1$2$3$bad$bad")


# -----------------------------------------------------------------------------
# JWT
# -----------------------------------------------------------------------------
def _token(**overrides):
    kwargs = dict(
        subject="user-1",
        token_type="access",
        secret=SECRET,
        issuer=ISSUER,
        audience=AUDIENCE,
        ttl_seconds=60,
        algorithm="HS256",
    )
    kwargs.update(overrides)
    return create_token(**kwargs)


def test_token_roundtrip() -> None:
    claims = decode_token(
        _token(), secret=SECRET, issuer=ISSUER, audience=AUDIENCE, expected_type="access"
    )
    assert claims["sub"] == "user-1"
    assert claims["typ"] == "access"


def test_refresh_token_cannot_be_used_as_access() -> None:
    refresh = _token(token_type="refresh")
    with pytest.raises(AuthenticationError):
        decode_token(
            refresh, secret=SECRET, issuer=ISSUER, audience=AUDIENCE, expected_type="access"
        )


def test_tampered_signature_is_rejected() -> None:
    with pytest.raises(AuthenticationError):
        decode_token(
            _token(), secret="other-secret", issuer=ISSUER, audience=AUDIENCE, expected_type="access"
        )


def test_expired_token_is_rejected() -> None:
    expired = _token(ttl_seconds=-30)
    with pytest.raises(AuthenticationError):
        decode_token(
            expired, secret=SECRET, issuer=ISSUER, audience=AUDIENCE, expected_type="access"
        )


def test_wrong_audience_is_rejected() -> None:
    with pytest.raises(AuthenticationError):
        decode_token(
            _token(), secret=SECRET, issuer=ISSUER, audience="someone-else", expected_type="access"
        )


# -----------------------------------------------------------------------------
# Rate limiting
# -----------------------------------------------------------------------------
async def test_bucket_allows_burst_then_limits() -> None:
    limiter = TokenBucketLimiter(capacity=3, refill_per_minute=6, name="test")
    for _ in range(3):
        await limiter.acquire("user")

    with pytest.raises(RateLimited) as excinfo:
        await limiter.acquire("user")
    assert excinfo.value.retry_after > 0


async def test_buckets_are_isolated_per_key() -> None:
    limiter = TokenBucketLimiter(capacity=1, refill_per_minute=1)
    await limiter.acquire("a")
    with pytest.raises(RateLimited):
        await limiter.acquire("a")
    await limiter.acquire("b")  # a different user is unaffected


async def test_refill_restores_capacity() -> None:
    # 600/min = 10 tokens per second, so 100 ms buys ~1 token.
    limiter = TokenBucketLimiter(capacity=1, refill_per_minute=600)
    await limiter.acquire("user")
    with pytest.raises(RateLimited):
        await limiter.acquire("user")
    time.sleep(0.15)
    await limiter.acquire("user")  # refilled, no exception
