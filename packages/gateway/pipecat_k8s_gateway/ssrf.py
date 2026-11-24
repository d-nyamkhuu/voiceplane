"""Outbound URL validation to prevent Server-Side Request Forgery (SSRF)."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
from typing import Any
from urllib.parse import urlparse

BLOCKED_HOSTNAMES: frozenset[str] = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "metadata.google.internal",
        "metadata.goog",
        "metadata",
        "kubernetes",
        "kubernetes.default",
        "kubernetes.default.svc",
        "kubernetes.default.svc.cluster.local",
    }
)

BLOCKED_SUFFIXES: tuple[str, ...] = (
    ".local",
    ".internal",
    ".localhost",
    ".svc.cluster.local",
    ".cluster.local",
)


class SSRFBlockedError(ValueError):
    """Raised when an outbound URL targets a forbidden scheme, host, or IP range."""


def _is_host_allowlisted(hostname: str, allow_hosts: list[str] | None) -> bool:
    if not allow_hosts:
        return False
    host = hostname.lower().rstrip(".")
    for pattern in allow_hosts:
        pat = pattern.strip().lower().rstrip(".")
        if not pat:
            continue
        if pat.startswith("*."):
            suffix = pat[1:]  # ".example.local"
            if host.endswith(suffix) and len(host) > len(suffix):
                return True
        elif host == pat:
            return True
    return False


def _is_forbidden_ip(ip_str: str) -> bool:
    ip = ipaddress.ip_address(ip_str)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or not ip.is_global
    )


def _resolve_host_ips(hostname: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    return list({info[4][0] for info in infos})


async def validate_outbound_url(
    url: str,
    *,
    allow_internal_hosts: list[str] | None = None,
    require_https: bool = False,
    resolve_dns: bool = True,
) -> str:
    """Validate that an outbound URL is safe from SSRF before performing HTTP requests.

    Blocks non-HTTP(S) schemes, embedded credentials, cloud metadata/cluster-internal
    hostnames, and any hostname resolving to private/loopback/link-local/reserved IPs
    unless explicitly matched by ``allow_internal_hosts``.
    """
    cleaned = url.strip()
    parsed = urlparse(cleaned)
    allowed_schemes = ("https",) if require_https else ("http", "https")
    if parsed.scheme not in allowed_schemes:
        raise SSRFBlockedError(
            f"URL scheme '{parsed.scheme}' is not permitted (allowed: {', '.join(allowed_schemes)})"
        )
    if not parsed.hostname:
        raise SSRFBlockedError("URL must include a valid hostname")
    if parsed.username or parsed.password:
        raise SSRFBlockedError("URL must not contain embedded credentials")

    hostname = parsed.hostname.lower().rstrip(".")
    if _is_host_allowlisted(hostname, allow_internal_hosts):
        return cleaned

    # Direct IP literal check
    is_ip_literal = False
    try:
        ipaddress.ip_address(hostname)
        is_ip_literal = True
    except ValueError:
        is_ip_literal = False

    if is_ip_literal:
        if _is_forbidden_ip(hostname):
            raise SSRFBlockedError(
                f"Target IP '{hostname}' is in a restricted/private network range"
            )
        return cleaned

    if hostname in BLOCKED_HOSTNAMES or any(hostname.endswith(s) for s in BLOCKED_SUFFIXES):
        raise SSRFBlockedError(
            f"Target hostname '{hostname}' is restricted; add it to "
            "PIPECAT_ALLOWED_INTERNAL_HOSTS if intentional"
        )

    if resolve_dns:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        try:
            ips = await asyncio.to_thread(_resolve_host_ips, hostname, port)
        except OSError as exc:
            raise SSRFBlockedError(f"Could not resolve target hostname '{hostname}'") from exc
        if not ips:
            raise SSRFBlockedError(f"Hostname '{hostname}' resolved to no addresses")
        for ip_str in ips:
            if _is_forbidden_ip(ip_str):
                raise SSRFBlockedError(
                    f"Target hostname '{hostname}' resolved to restricted address"
                )

    return cleaned


# ---------------------------------------------------------------------------
# Connection-time enforcement (H9). validate_outbound_url() alone has a DNS-rebinding window:
# it resolves once, then the HTTP client resolves again. These clients resolve the hostname
# themselves, refuse restricted addresses, and connect to the checked IP. TLS still uses the
# original hostname for SNI and certificate verification (httpcore passes the origin host to
# start_tls), so certificate checks are unchanged.
# ---------------------------------------------------------------------------

import httpcore  # noqa: E402
import httpx  # noqa: E402


class _SafeNetworkBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, allow_internal_hosts: list[str] | None) -> None:
        self._inner = httpcore.AnyIOBackend()
        self._allow = allow_internal_hosts

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.AsyncNetworkStream:
        hostname = host.lower().rstrip(".")
        if _is_host_allowlisted(hostname, self._allow):
            return await self._inner.connect_tcp(
                host, port, timeout=timeout, local_address=local_address,
                socket_options=socket_options,
            )
        try:
            ipaddress.ip_address(hostname)
            candidates = [hostname]
        except ValueError:
            if hostname in BLOCKED_HOSTNAMES or any(hostname.endswith(s) for s in BLOCKED_SUFFIXES):
                raise httpcore.ConnectError(f"Blocked by SSRF policy: '{hostname}'") from None
            try:
                candidates = await asyncio.to_thread(_resolve_host_ips, hostname, port)
            except OSError as exc:
                raise httpcore.ConnectError(f"Could not resolve '{hostname}'") from exc
        if not candidates or any(_is_forbidden_ip(ip) for ip in candidates):
            raise httpcore.ConnectError(
                f"Blocked by SSRF policy: '{hostname}' resolves to a restricted address"
            )
        return await self._inner.connect_tcp(
            candidates[0], port, timeout=timeout, local_address=local_address,
            socket_options=socket_options,
        )

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


class SafeAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """httpx transport whose every TCP connection is checked against the SSRF policy."""

    def __init__(self, allow_internal_hosts: list[str] | None = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        ssl_context = httpx.create_ssl_context(verify=kwargs.get("verify", True))
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=100,
            http1=True,
            http2=False,
            network_backend=_SafeNetworkBackend(allow_internal_hosts),
        )


def safe_async_client(
    allow_internal_hosts: list[str] | None = None, **kwargs: Any
) -> httpx.AsyncClient:
    """An httpx.AsyncClient for tenant-influenced URLs: no redirects, SSRF-checked connects."""
    kwargs.setdefault("follow_redirects", False)
    kwargs.setdefault("trust_env", False)
    return httpx.AsyncClient(
        transport=SafeAsyncHTTPTransport(allow_internal_hosts=allow_internal_hosts), **kwargs
    )
