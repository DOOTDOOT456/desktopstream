"""Domain errors.

Every failure the client can meaningfully react to is one of these, so the API
layer maps them to a stable JSON envelope instead of leaking tracebacks:

    {"error": {"code": "rate_limited", "message": "..."}}
"""

from __future__ import annotations


class AppError(Exception):
    """Base class for expected, client-facing failures."""

    status_code: int = 400
    code: str = "bad_request"

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        super().__init__(message or self.code)
        self.message = message or self.code
        if code:
            self.code = code


class AuthenticationError(AppError):
    status_code = 401
    code = "authentication_failed"


class PermissionDenied(AppError):
    status_code = 403
    code = "permission_denied"


class NotFound(AppError):
    status_code = 404
    code = "not_found"


class Conflict(AppError):
    status_code = 409
    code = "conflict"


class RateLimited(AppError):
    status_code = 429
    code = "rate_limited"

    def __init__(self, retry_after: float, message: str = "too many requests") -> None:
        super().__init__(message)
        self.retry_after = retry_after


class MediaError(AppError):
    """Capture/encoder/PeerConnection failure."""

    status_code = 503
    code = "media_unavailable"
