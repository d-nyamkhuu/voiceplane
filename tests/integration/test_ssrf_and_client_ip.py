"""Outbound SSRF protection, and client-IP resolution behind trusted proxies and the nginx
proxy secret."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Request
from gateway_profiles import STATIC_KEY_SETTINGS
from voiceplane_gateway.config import GatewaySettings
from voiceplane_gateway.rate_limit import client_ip
from voiceplane_gateway.ssrf import SSRFBlockedError, safe_async_client, validate_outbound_url


# Security remediation, finding H-3, H-10.
async def test_ssrf_validator_and_trusted_proxy_client_ip() -> None:
    for bad in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8000/metrics",
        "http://10.0.0.5:6379/",
        "http://[::ffff:169.254.169.254]/",
        "http://metadata.google.internal/",
        "http://voiceplane-redis.voiceplane-system.svc.cluster.local:6379",
        "file:///etc/passwd",
        "https://user:pass@example.com/",
    ):
        with pytest.raises(SSRFBlockedError):
            await validate_outbound_url(bad, resolve_dns=False)

    # Explicit internal allowlist permits on-prem model servers
    ok = await validate_outbound_url(
        "http://vllm.ai-models.svc.cluster.local:8000/v1",
        allow_internal_hosts=["*.ai-models.svc.cluster.local"],
        resolve_dns=False,
    )
    assert ok.startswith("http://vllm.")

    # H-10: X-Forwarded-For / Forwarded / X-Real-IP ignored unless peer is in trusted_proxies
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/auth/login",
        "headers": [(b"x-forwarded-for", b"1.2.3.4")],
        "client": ("198.51.100.20", 12345),
    }
    req = Request(scope)
    assert client_ip(req, trusted_proxies=[]) == "198.51.100.20"
    assert client_ip(req, trusted_proxies=["198.51.100.0/24"]) == "1.2.3.4"

    # Multi-hop XFF picks rightmost untrusted external IP (ignores spoofed leftmost IP)
    req_multi = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/login",
            "headers": [(b"x-forwarded-for", b"9.9.9.9, 203.0.113.45, 10.244.0.10")],
            "client": ("10.244.0.244", 44321),
        }
    )
    assert client_ip(req_multi, trusted_proxies=["10.0.0.0/8"]) == "203.0.113.45"

    # RFC 7239 Forwarded header (IPv6 with port + proto) when XFF absent
    req_fwd = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/login",
            "headers": [
                (b"forwarded", b'for="[2001:db8:cafe::17]:4711";proto=https, for=10.1.0.2')
            ],
            "client": ("10.244.0.244", 44321),
        }
    )
    assert client_ip(req_fwd, trusted_proxies=["10.0.0.0/8"]) == "2001:db8:cafe::17"
    assert client_ip(req_fwd, trusted_proxies=[]) == "10.244.0.244"

    # X-Real-IP fallback when neither XFF nor Forwarded is present
    req_real = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/login",
            "headers": [(b"x-real-ip", b"198.51.100.77")],
            "client": ("10.244.0.244", 44321),
        }
    )
    assert client_ip(req_real, trusted_proxies=["10.0.0.0/8"]) == "198.51.100.77"
    assert client_ip(req_real, trusted_proxies=[]) == "10.244.0.244"


# Combined security review 2026-11-24, finding H9.
async def test_safe_client_refuses_private_targets_at_connect_time() -> None:
    async with safe_async_client(timeout=2.0) as client:
        for url in ("http://127.0.0.1:1/", "http://169.254.169.254/", "http://localhost/"):
            with pytest.raises(httpx.ConnectError, match="SSRF"):
                await client.get(url)


# Combined security review 2026-11-24, finding M7.
async def test_xff_requires_proxy_secret(
    tmp_path: Path, gateway_app, asgi_client, store
) -> None:
    proxy_secret = "nginx-proxy-shared-secret-0123456789abcdef"
    app = gateway_app(
        # E5: without the nginx header, X-Forwarded-For is honoured only from peers listed in
        # trusted_proxies (an ingress controller); this peer is not one of them.
        **STATIC_KEY_SETTINGS,
        proxy_shared_secret=proxy_secret,
        trusted_proxies="192.0.2.0/24",
    )
    async with app.router.lifespan_context(app):
        async with asgi_client(app, base_url="http://gateway.test", client=("10.0.0.7", 1234)) as c:
            bad = {"email": "x@review.local", "password": "wrong-password"}
            await c.post("/auth/login", json=bad, headers={"X-Forwarded-For": "6.6.6.6"})
            await c.post(
                "/auth/login",
                json=bad,
                headers={"X-Forwarded-For": "7.7.7.7", "X-Voiceplane-Proxy-Secret": proxy_secret},
            )
        logs = await store.list_audit_logs(limit=10)
        ips = {entry.ipAddress for entry in logs if entry.action == "auth.login_failed"}
        assert ips == {"10.0.0.7", "7.7.7.7"}


# Post-remediation review 2026-11-24, finding E5.
def test_trusted_proxies_honoured_without_nginx_header() -> None:
    from starlette.requests import Request
    from voiceplane_gateway.rate_limit import client_ip

    settings = GatewaySettings(
        proxy_shared_secret="p" * 40, trusted_proxies="10.0.0.0/8", jwt_secret="j" * 40
    )
    app = SimpleNamespace(state=SimpleNamespace(ctx=SimpleNamespace(settings=settings)))

    def req(peer: str, headers: dict[str, str]) -> Request:
        return Request(
            {
                "type": "http",
                "app": app,
                "client": (peer, 1234),
                "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            }
        )

    # Ingress controller (trusted) in front of the gateway, no nginx header.
    assert client_ip(req("10.1.2.3", {"X-Forwarded-For": "203.0.113.7"})) == "203.0.113.7"
    # Untrusted peer cannot spoof.
    assert client_ip(req("198.51.100.9", {"X-Forwarded-For": "203.0.113.7"})) == "198.51.100.9"
    # nginx with the right secret.
    good = {"X-Voiceplane-Proxy-Secret": "p" * 40, "X-Forwarded-For": "203.0.113.8"}
    assert client_ip(req("10.9.9.9", good)) == "203.0.113.8"
    # A wrong secret is never trusted, even from a trusted CIDR.
    bad = {"X-Voiceplane-Proxy-Secret": "nope", "X-Forwarded-For": "203.0.113.8"}
    assert client_ip(req("10.9.9.9", bad)) == "10.9.9.9"
