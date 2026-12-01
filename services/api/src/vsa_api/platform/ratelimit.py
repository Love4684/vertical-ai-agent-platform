"""Redis fixed-window rate limiter and the per-user request limits (FREEZE §10).

A minimal counter-per-window limiter: the first request in a window sets the
key's TTL; requests beyond ``limit`` within the window are rejected. The
``enforce_rate_limit`` dependency applies the frozen per-user limits (60/min for
writes, 300/min for reads) and records the outcome so the HTTP middleware can
emit ``RateLimit-*`` headers on the response.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends
from redis.asyncio import Redis
from starlette.requests import Request
from starlette.responses import Response

from vsa_api.platform.auth.deps import Principal, require_principal
from vsa_api.platform.cache.redis import get_cache_redis
from vsa_api.platform.errors import TooManyRequestsError

WRITE_LIMIT_PER_MINUTE = 60
READ_LIMIT_PER_MINUTE = 300
_WINDOW_SECONDS = 60
_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True)
class RateLimitStatus:
    limit: int
    remaining: int
    reset_seconds: int


class RateLimitError(Exception):
    """Raised when a caller exceeds the configured request rate."""

    def __init__(self, message: str, status: RateLimitStatus | None = None) -> None:
        super().__init__(message)
        self.status = status


class RateLimiter:
    def __init__(self, redis: Redis, *, limit: int, window_seconds: int) -> None:
        self._redis = redis
        self._limit = limit
        self._window = window_seconds

    async def check(self, key: str) -> RateLimitStatus:
        redis_key = f"ratelimit:{key}"
        count = await self._redis.incr(redis_key)
        if count == 1:
            await self._redis.expire(redis_key, self._window)
        ttl = await self._redis.ttl(redis_key)
        if ttl is None or ttl < 0:
            # Defensive: a key without a TTL would block the caller forever.
            await self._redis.expire(redis_key, self._window)
            ttl = self._window
        status = RateLimitStatus(
            limit=self._limit,
            remaining=max(self._limit - count, 0),
            reset_seconds=ttl,
        )
        if count > self._limit:
            raise RateLimitError(f"Rate limit of {self._limit} exceeded.", status)
        return status


async def enforce_rate_limit(
    request: Request,
    principal: Annotated[Principal, Depends(require_principal)],
) -> None:
    """Per-user limit: 60/min for writes, 300/min for reads."""
    write = request.method not in _SAFE_METHODS
    limiter = RateLimiter(
        get_cache_redis(),
        limit=WRITE_LIMIT_PER_MINUTE if write else READ_LIMIT_PER_MINUTE,
        window_seconds=_WINDOW_SECONDS,
    )
    bucket = f"{principal.user_id}:{'w' if write else 'r'}"
    try:
        request.state.ratelimit = await limiter.check(bucket)
    except RateLimitError as exc:
        request.state.ratelimit = exc.status
        raise TooManyRequestsError("Rate limit exceeded; retry shortly.") from exc


async def ratelimit_headers_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Emit ``RateLimit-*`` (and ``Retry-After`` on 429) from the dependency's result."""
    response = await call_next(request)
    status: RateLimitStatus | None = getattr(request.state, "ratelimit", None)
    if status is not None:
        response.headers["RateLimit-Limit"] = str(status.limit)
        response.headers["RateLimit-Remaining"] = str(status.remaining)
        response.headers["RateLimit-Reset"] = str(status.reset_seconds)
        if response.status_code == 429:
            response.headers["Retry-After"] = str(status.reset_seconds)
    return response
