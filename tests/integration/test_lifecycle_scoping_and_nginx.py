"""Regression tests for pod auto-stop lifecycle, All-Orgs (*) guardrails, and Nginx SPA chart."""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path

import fakeredis.aioredis
import httpx
import pytest
from pipecat_k8s_common.constants import PodState, ReusePolicy, TransportType
from pipecat_k8s_common.models import ActivatePodRequest
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_runner.server import AgentRunner


@pytest.mark.asyncio
async def test_runner_force_stop_does_not_deadlock_begin_drain() -> None:
    """When /stop is invoked, begin_drain must not hang waiting on drainGracePeriodSeconds."""
    started = asyncio.Event()

    async def stubborn_bot(_args) -> None:
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            raise

    runner = AgentRunner(
        bot_fn=stubborn_bot,
        pod_name="pod-stop-test",
        reuse_policy=ReusePolicy.NEVER,
        auto_exit_on_complete=False,
    )
    await runner.run_prewarm()
    await runner.activate(
        ActivatePodRequest(
            sessionId="sess-1",
            agentName="bot",
            transport=TransportType.LIVEKIT,
            livekitUrl="ws://localhost:7880",
            livekitToken="tok",
            roomName="room-1",
        )
    )
    await asyncio.wait_for(started.wait(), timeout=2.0)

    # Simulate /stop followed by SIGTERM drain
    runner._force_stop = True
    if runner._cancel_event:
        runner._cancel_event.set()
    await asyncio.wait_for(runner.begin_drain(), timeout=3.0)
    assert runner.state == PodState.TERMINATED


@pytest.mark.asyncio
async def test_all_organizations_wildcard_denied_for_org_scoped_endpoints(tmp_path: Path) -> None:
    """Organization-scoped endpoints must reject namespace='*' with HTTP 400."""
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'wildcard.db'}")
    k8s = K8sControlPlane(default_namespace="pipecat-agents")
    k8s.connected = True
    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="wildcard-jwt-secret-32-chars-minimum",
        admin_email="sys@test.local",
        admin_password="SysPassword123!",
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=k8s, session_store=store
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        # https base URL so the client keeps the Secure session cookie (cookie-only browser auth).
        async with httpx.AsyncClient(transport=transport, base_url="https://test") as client:
            login = await client.post(
                "/auth/login",
                json={"email": "sys@test.local", "password": "SysPassword123!"},
            )
            assert login.status_code == 200
            assert "accessToken" not in login.json()
            hdr: dict[str, str] = {}

            checks = [
                ("POST", "/v1/public/my-bot/start?namespace=*", {"transport": "livekit"}),
                ("GET", "/v1/agents/my-bot?namespace=*", None),
                (
                    "POST",
                    "/v1/agents",
                    {"name": "my-bot", "namespace": "*", "spec": {"image": "repo/bot:v1"}},
                ),
                ("PATCH", "/v1/agents/my-bot/scale?namespace=*", {"minAgents": 1, "maxAgents": 2}),
                ("DELETE", "/v1/agents/my-bot?namespace=*", None),
                ("GET", "/v1/pods/pod-1/logs?namespace=*", None),
                ("POST", "/v1/secrets?namespace=*", {"name": "s1", "data": {"K": "V"}}),
                (
                    "POST",
                    "/v1/secrets/image-pull?namespace=*",
                    {"name": "reg", "server": "ghcr.io", "username": "u", "password": "p"},
                ),
                ("DELETE", "/v1/secrets/s1?namespace=*", None),
                ("POST", "/v1/providers/openai/models?namespace=*", {}),
                (
                    "POST",
                    "/v1/providers/configure?namespace=*",
                    {"secretSetName": "ai-secrets", "secrets": {"OPENAI_API_KEY": "sk-123"}},
                ),
                ("POST", "/v1/projects", {"name": "bad", "namespace": "*"}),
            ]
            for method, path, body in checks:
                resp = await client.request(method, path, headers=hdr, json=body)
                expected = (400, 422) if path == "/v1/projects" else (400,)
                assert resp.status_code in expected, (
                    f"{method} {path} returned {resp.status_code}: {resp.text}"
                )

    await redis.aclose()
    await store.close()


def test_helm_chart_renders_nginx_dashboard_and_split_ingress() -> None:
    """Helm chart renders dedicated Nginx dashboard service and routes API vs SPA in Ingress."""
    # helm template has no cluster access: productionGuard needs a declared client-side render
    # (global.clientSideRender) with its inputs; see tests/unit/test_chart_guards.py.
    import secrets

    client_side = [
        "--set", "global.clientSideRender=true",
        "--set", "networkPolicy.apiServerCidrs[0]=172.18.0.2/32",
        "--set", "gateway.existingSecret=pipecat-app",
        "--set", f"gateway.proxySharedSecret={secrets.token_hex(24)}",
        "--set", f"livekit.apiKey=API{secrets.token_hex(8)}",
        "--set", f"livekit.apiSecret={secrets.token_hex(24)}",
        "--set", f"redis.password={secrets.token_hex(24)}",
        "--set", f"coturn.sharedSecret={secrets.token_hex(24)}",
    ]  # fmt: skip
    res = subprocess.run(
        [
            "helm",
            "template",
            "web",
            "charts/pipecat-kubernetes",
            *client_side,
            "--set",
            "gateway.ingress.enabled=true",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    rendered = res.stdout
    assert "name: web-dashboard" in rendered
    assert "GATEWAY_UPSTREAM" in rendered
    assert "PIPECAT_PROXY_SHARED_SECRET" in rendered
    assert "path: /nginx-healthz" in rendered
    assert "path: /v1" in rendered
    assert "name: web-gateway" in rendered


DASHBOARD_DIR = Path(__file__).resolve().parents[2] / "dashboard"


def _nginx_locations(conf: str) -> dict[str, str]:
    """Map 'location <spec>' -> body for the (non-nested) location blocks of the server."""
    blocks: dict[str, str] = {}
    for match in re.finditer(r"location\s+([^{]+)\{(.*?)\n    \}", conf, re.S):
        blocks[match.group(1).strip()] = match.group(2)
    return blocks


def test_nginx_template_never_proxies_metrics_or_internal_and_sets_proxy_headers() -> None:
    conf = (DASHBOARD_DIR / "nginx.conf.template").read_text(encoding="utf-8")
    proxy = (DASHBOARD_DIR / "proxy-gateway.conf.template").read_text(encoding="utf-8")
    locations = _nginx_locations(conf)

    # M6: /metrics and /internal are answered by nginx itself, never proxied.
    assert "return 404" in locations["= /metrics"]
    assert "proxy_pass" not in locations["= /metrics"]
    assert "return 404" in locations["^~ /internal"]
    assert "server_tokens off;" in conf

    # M7: every proxied location uses the shared proxy snippet (XFF overwrite + proxy secret).
    proxied = {k: v for k, v in locations.items() if "proxy_pass" in v}
    assert set(proxied) == {"/v1/", "/auth/", "/scim/", "/ws/", "= /healthz"}
    for body in proxied.values():
        assert "include /etc/nginx/snippets/proxy-gateway.conf;" in body
    assert "$proxy_add_x_forwarded_for" not in conf + proxy
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in proxy
    assert 'proxy_set_header X-Pipecat-Proxy-Secret "${PIPECAT_PROXY_SHARED_SECRET}";' in proxy


def test_nginx_security_headers_in_every_location() -> None:
    conf = (DASHBOARD_DIR / "nginx.conf.template").read_text(encoding="utf-8")
    headers = (DASHBOARD_DIR / "security-headers.conf.template").read_text(encoding="utf-8")
    for spec, body in _nginx_locations(conf).items():
        assert "include /etc/nginx/snippets/security-headers.conf;" in body, spec
    csp = next(line for line in headers.splitlines() if "Content-Security-Policy" in line)
    for directive in (
        "default-src 'self'",
        "frame-ancestors 'none'",
        "object-src 'none'",
        "base-uri 'none'",
        "img-src 'self' data:",
        "connect-src 'self'",
        "${PIPECAT_CSP_CONNECT_SRC}",
    ):
        assert directive in csp
    for name in (
        "Strict-Transport-Security",
        "Permissions-Policy",
        'X-Frame-Options "DENY"',
        "X-Content-Type-Options",
        "Referrer-Policy",
    ):
        assert name in headers
    assert "microphone=(self)" in headers


def test_dashboard_dockerfile_envsubst_filter_and_plain_npm_ci() -> None:
    dockerfile = (DASHBOARD_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "npm ci || npm install" not in dockerfile
    assert "RUN npm ci\n" in dockerfile
    for var in ("GATEWAY_UPSTREAM", "PIPECAT_PROXY_SHARED_SECRET", "PIPECAT_CSP_CONNECT_SRC"):
        assert var in dockerfile.split("NGINX_ENVSUBST_FILTER=")[1].splitlines()[0]
    assert "/etc/nginx/templates/snippets/security-headers.conf.template" in dockerfile
