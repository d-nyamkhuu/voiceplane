"""Redis-backed fixed/sliding window rate limiter for login and session-start endpoints."""

from __future__ import annotations

import hmac
import ipaddress
import re
import time

from fastapi import HTTPException, Request, WebSocket
from redis.asyncio import Redis

_FORWARDED_FOR_RE = re.compile(r'for=(?:"([^"]+)"|([^;,\s]+))', re.IGNORECASE)


def _normalize_ip(raw: str) -> str | None:
    """Parse and normalize an IPv4/IPv6 literal, stripping optional quotes, brackets, or port."""
    val = raw.strip().strip('"').strip("'")
    if not val or val.lower() == "unknown" or val.startswith("_"):
        return None
    if val.startswith("["):
        # Bracketed IPv6, optionally followed by :port (e.g. [2001:db8::1]:443)
        end = val.find("]")
        if end == -1:
            return None
        val = val[1:end]
    elif val.count(":") == 1 and "." in val:
        # IPv4 with port (e.g. 203.0.113.10:54321)
        val = val.rsplit(":", 1)[0]
    try:
        return str(ipaddress.ip_address(val))
    except ValueError:
        return None


def _ip_in_trusted(ip_str: str, trusted_proxies: list[str]) -> bool:
    if not trusted_proxies:
        return False
    normalized = _normalize_ip(ip_str)
    if normalized is None:
        return False
    addr = ipaddress.ip_address(normalized)
    for entry in trusted_proxies:
        try:
            net = ipaddress.ip_network(entry, strict=False)
            if addr in net:
                return True
        except ValueError:
            continue
    return False


def _pick_rightmost_untrusted(hops: list[str], trusted_proxies: list[str]) -> str | None:
    valid_hops = [ip for raw in hops if (ip := _normalize_ip(raw)) is not None]
    if not valid_hops:
        return None
    for hop in reversed(valid_hops):
        if not _ip_in_trusted(hop, trusted_proxies):
            return hop[:64]
    return valid_hops[0][:64]


def _extract_rfc7239_forwarded_hops(header_val: str) -> list[str]:
    """Extract ordered client IP hops from RFC 7239 ``Forwarded`` header."""
    hops: list[str] = []
    for m in _FORWARDED_FOR_RE.finditer(header_val):
        raw = m.group(1) or m.group(2) or ""
        if raw:
            hops.append(raw)
    return hops


def client_ip(request: Request | WebSocket, trusted_proxies: list[str] | None = None) -> str:
    """Resolve client IP without blindly trusting spoofable proxy headers.

    Only consults ``X-Forwarded-For``, RFC 7239 ``Forwarded``, and ``X-Real-IP`` when
    the direct TCP peer IP is in ``trusted_proxies`` (``VOICEPLANE_TRUSTED_PROXIES``),
    returning the rightmost untrusted hop.
    """
    peer = request.client.host if request.client else "unknown"
    app = request.scope.get("app")
    ctx = getattr(getattr(app, "state", None), "ctx", None)
    proxies = trusted_proxies
    if proxies is None:
        proxies = ctx.settings.parsed_trusted_proxies() if ctx is not None else []

    # M7: when the dashboard proxy authenticates itself with a shared secret, X-Forwarded-For
    # is honoured on requests carrying it. nginx overwrites (never appends) the header with
    # $remote_addr, so the last hop is the real client. A request presenting a *wrong* secret
    # is someone impersonating nginx and gets its TCP peer address.
    # E5: requests without the header (Ingress / HTTPRoute traffic for /v1, /auth, /scim, /ws
    # bypasses nginx) fall through to the ``trusted_proxies`` rules below, so an ingress
    # controller listed there no longer puts every client into one rate-limit bucket.
    proxy_secret = ctx.settings.proxy_shared_secret if ctx is not None else ""
    if proxy_secret:
        presented = request.headers.get("x-voiceplane-proxy-secret", "")
        if presented:
            if hmac.compare_digest(presented.encode(), proxy_secret.encode()):
                # Evaluate nginx's $remote_addr (X-Forwarded-For) FIRST. Only unwrap
                # X-Original-Forwarded-For when nginx's TCP peer itself is in trusted_proxies,
                # preventing direct clients from spoofing IPs via X-Original-Forwarded-For.
                xff_raw = request.headers.get("x-forwarded-for") or ""
                xff_hops = [h for h in xff_raw.split(",") if h.strip()]
                nginx_peer = _normalize_ip(xff_hops[-1]) if xff_hops else None
                if nginx_peer:
                    if proxies and _ip_in_trusted(nginx_peer, proxies):
                        orig_hdr = request.headers.get("x-original-forwarded-for") or ""
                        orig_hops = [h for h in orig_hdr.split(",") if h.strip()]
                        picked = (
                            _pick_rightmost_untrusted(orig_hops, proxies)
                            if orig_hops
                            else _pick_rightmost_untrusted(xff_hops, proxies)
                        )
                        if picked:
                            return picked
                    return nginx_peer[:64]
            return peer[:64]

    if proxies and _ip_in_trusted(peer, proxies):
        xff = request.headers.get("x-forwarded-for", "")
        if xff:
            picked = _pick_rightmost_untrusted(xff.split(","), proxies)
            if picked:
                return picked

        forwarded = request.headers.get("forwarded", "")
        if forwarded:
            picked = _pick_rightmost_untrusted(_extract_rfc7239_forwarded_hops(forwarded), proxies)
            if picked:
                return picked

        real_ip = request.headers.get("x-real-ip", "")
        if real_ip:
            normalized = _normalize_ip(real_ip)
            if normalized:
                return normalized[:64]

    return peer[:64]


_RATE_LIMIT_LUA = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then
  redis.call('EXPIRE', KEYS[1], tonumber(ARGV[1]))
end
return count
"""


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
    key = f"voiceplane:rl:{bucket}:{identifier}:{minute_slot}"
    count = int(await redis.eval(_RATE_LIMIT_LUA, 1, key, "65"))  # type: ignore[misc]
    if count > limit_per_minute:
        retry_after = max(1, 60 - int(time.time() % 60))
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded ({limit_per_minute}/min). Retry after {retry_after}s.",
            headers={"Retry-After": str(retry_after)},
        )
