"""Redis-backed fixed/sliding window rate limiter for login and session-start endpoints."""

from __future__ import annotations

import time

from fastapi import HTTPException, Request
from redis.asyncio import Redis


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",", 1)[0].strip()
    if request.client:
        return request.client.host
    return "unknown"


async def enforce_rate_limit(
    redis: Redis,
    bucket: str,
    identifier: str,
    limit_per_minute: int,
) -> None:
    """Enforce a per-minute Redis rate limit; raises HTTP 429 with Retry-After when exceeded."""
    if limit_per_minute <= 0:
        return
    minute_slot = int(time.time() // 60)
    key = f"pipecat:rl:{bucket}:{identifier}:{minute_slot}"
    count = await redis.incr(key)
    if count == 1:
        await redis.expire(key, 65)
    if count > limit_per_minute:
        retry_after = max(1, 60 - int(time.time() % 60))
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded ({limit_per_minute}/min). Retry after {retry_after}s.",
            headers={"Retry-After": str(retry_after)},
        )
