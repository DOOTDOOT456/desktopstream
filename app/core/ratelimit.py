"""In-process token-bucket rate limiting for signaling and login.

Signaling is chatty (an ICE candidate every few milliseconds while a viewer
connects), so a fixed window would punish healthy clients. A token bucket gives
a burst allowance plus a steady refill rate, which matches real browser traffic.

Keyed by user id when authenticated, otherwise by client IP. For a multi-node
deployment swap the bucket store for Redis (``INCR`` + ``EXPIRE`` or a Lua
token bucket) - the public surface stays identical.
"""

from __future__ import annotations

import asyncio
import time

from app.core.errors import RateLimited


class TokenBucketLimiter:
    def __init__(self, capacity: int, refill_per_minute: int, *, name: str = "limiter") -> None:
        self.name = name
        self._capacity = float(max(capacity, 1))
        self._refill_per_second = max(refill_per_minute, 1) / 60.0
        # key -> (tokens, last_refill_monotonic)
        self._buckets: dict[str, tuple[float, float]] = {}
        self._lock = asyncio.Lock()
        self._last_sweep = time.monotonic()

    async def acquire(self, key: str, cost: float = 1.0) -> None:
        """Consume ``cost`` tokens or raise ``RateLimited`` with Retry-After."""
        now = time.monotonic()
        async with self._lock:
            tokens, last = self._buckets.get(key, (self._capacity, now))
            tokens = min(self._capacity, tokens + (now - last) * self._refill_per_second)

            if tokens < cost:
                self._buckets[key] = (tokens, now)
                retry_after = (cost - tokens) / self._refill_per_second
                raise RateLimited(retry_after=retry_after, message="rate limit exceeded")

            self._buckets[key] = (tokens - cost, now)
            self._maybe_sweep(now)

    async def reset(self, key: str) -> None:
        async with self._lock:
            self._buckets.pop(key, None)

    def _maybe_sweep(self, now: float) -> None:
        """Drop idle buckets so memory cannot grow with churned IPs."""
        if now - self._last_sweep < 300:
            return
        self._last_sweep = now
        idle_after = 900
        stale = [k for k, (_, last) in self._buckets.items() if now - last > idle_after]
        for key in stale:
            self._buckets.pop(key, None)

    @property
    def size(self) -> int:
        return len(self._buckets)
