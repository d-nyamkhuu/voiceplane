"""Redis-backed fixed/sliding window rate limiter for login and session-start endpoints."""

from __future__ import annotations

import ipaddress
import time

from fastapi import HTTPException, Request, WebSocket
from redis.asyncio import Redis


def _ip_in_trusted(ip_str: str, trusted_proxies: list[str]) -> bool:
    if not trusted_proxies:
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    for entry in trusted_proxies:
        try:
            net = ipaddress.ip_network(entry, strict=False)
            if addr in net:
                return True
        except ValueError:
            continue
    return False


def client_ip(request: Request | WebSocket, trusted_proxies: list[str] | None = None) -> str:
    """Resolve client IP without blindly trusting spoofable X-Forwarded-For headers.

    Only consults ``X-Forwarded-For`` when the direct peer IP is in ``trusted_proxies``
    (configured via ``PIPECAT_TRUSTED_PROXIES``), returning the rightmost untrusted hop.
    """
    peer = request.client.host if request.client else "unknown"
    proxies = trusted_proxies
    if proxies is None:
        ctx = getattr(request.app.state, "ctx", None)
        proxies = ctx.settings.parsed_trusted_proxies() if ctx is not None else []

    if proxies and _ip_in_trusted(peer, proxies):
        forwarded = request.headers.get("x-forwarded-for", "")
        if forwarded:
            hops = [h.strip() for h in forwarded.split(",") if h.strip()]
            for hop in reversed(hops):
                if not _ip_in_trusted(hop, proxies):
                    return hop[:64]
            if hops:
                return hops[0][:64]
    return peer[:64]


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
