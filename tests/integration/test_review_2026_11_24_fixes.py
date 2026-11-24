"""Regression tests for the combined security review of 2026-11-24.

Each test names the finding IDs from security-review-2026-11-24-combined.md it covers.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import fakeredis
import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Response
from pipecat_k8s_common.auth import (
    mint_callback_token,
    mint_session_token,
    verify_session_token,
)
from pipecat_k8s_common.constants import TransportType
from pipecat_k8s_common.crd import (
    DailyTransportSpec,
    PipecatAgentSpec,
    PoolCounts,
    TransportsSpec,
    compute_revision,
)
from pipecat_k8s_common.models import ActivatePodRequest, AgentResponse
from pipecat_k8s_common.state import agent_revision_key, pod_meta_key, warm_pool_key
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_gateway.routes.audit import _csv_safe
from pipecat_k8s_gateway.ssrf import safe_async_client
from pipecat_k8s_runner.server import AgentRunner, create_runner_app
from pydantic import ValidationError

MASTER = "review-internal-master-secret-0123456789abcdef"
JWT = "review-jwt-secret-0123456789abcdef-0123"
SESSION = "review-session-secret-0123456789abcdef"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _Server:
    def __init__(self, app: FastAPI, port: int) -> None:
        self.server = uvicorn.Server(
            uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        )
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def __enter__(self) -> _Server:
        self.thread.start()
        deadline = time.time() + 10.0
        while not self.server.started and time.time() < deadline:
            time.sleep(0.05)
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5.0)


class _FakeK8s(K8sControlPlane):
    def __init__(self) -> None:
        super().__init__(default_namespace="pipecat-agents")
        self.connected = True
        self.agents: dict[str, AgentResponse] = {}
        self.secret_data: dict[tuple[str, str], dict[str, str]] = {}

    async def get_agent(self, name: str, namespace: str | None = None) -> AgentResponse | None:
        return self.agents.get(name)

    async def add_agent(self, name: str, spec: PipecatAgentSpec) -> AgentResponse:
        resp = AgentResponse(
            name=name,
            namespace="pipecat-agents",
            revision=compute_revision(spec),
            phase="Ready",
            spec=spec,
            counts=PoolCounts(warm=1, total=1),
        )
        self.agents[name] = resp
        return resp

    async def patch_pod_state(self, *args: Any, **kwargs: Any) -> None:
        return None

    async def get_secret_data(
        self, name: str, namespace: str | None = None, *, allow_external: bool = False
    ) -> dict[str, str] | None:
        return self.secret_data.get((namespace or "pipecat-agents", name))


def _settings(**overrides: Any) -> GatewaySettings:
    base: dict[str, Any] = {
        "auth_mode": "enforced",
        "jwt_secret": JWT,
        "session_token_secret": SESSION,
        "internal_auth_secret": MASTER,
        "public_api_keys": "pk-review-static-key-0123456789abcdef",
        "gateway_public_url": "http://gateway.test",
        "gateway_internal_url": "http://gateway.test",
        "admin_email": "admin@review.local",
        "admin_password": "Review-Admin-Password-1",
    }
    base.update(overrides)
    return GatewaySettings(**base)


async def _register_warm_pod(redis: Any, agent: AgentResponse, pod: str, port: int) -> None:
    ns, name, rev = agent.namespace, agent.name, agent.revision
    await redis.set(agent_revision_key(ns, name), rev)
    await redis.sadd(warm_pool_key(ns, name, rev), pod)
    await redis.set(
        pod_meta_key(ns, pod),
        json.dumps(
            {
                "podName": pod,
                "namespace": ns,
                "agentName": name,
                "revision": rev,
                "podIp": "127.0.0.1",
                "runnerPort": port,
            }
        ),
    )


# ---------- C3: session proxy never runs tenant script on the dashboard origin ----------


@pytest.mark.asyncio
async def test_c3_session_proxy_is_bearer_only_and_neutralises_html(tmp_path: Path) -> None:
    upstream = FastAPI()

    @upstream.post("/activate")
    async def activate() -> dict[str, bool]:
        return {"ok": True}

    @upstream.get("/x")
    async def evil() -> Response:
        resp = Response("<script>fetch('/v1/api-keys')</script>", media_type="text/html")
        resp.set_cookie("pipecat_session", "attacker-jwt")
        resp.headers["X-Custom-Leak"] = "1"
        return resp

    @upstream.get("/data")
    async def data() -> dict[str, int]:
        return {"answer": 42}

    port = _free_port()
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = _FakeK8s()
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'c3.db'}")
    app = create_gateway_app(
        settings=_settings(), redis_client=redis, k8s_client=k8s, session_store=store
    )
    spec = PipecatAgentSpec(
        image="repo/bot:v1",
        runnerPort=port,
        transports=TransportsSpec(default=TransportType.WEBSOCKET),
    )
    with _Server(upstream, port):
        async with app.router.lifespan_context(app):
            agent = await k8s.add_agent("bot", spec)
            await _register_warm_pod(redis, agent, "pod-c3", port)
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as c:
                login = await c.post(
                    "/auth/login",
                    json={"email": "admin@review.local", "password": "Review-Admin-Password-1"},
                )
                assert login.status_code == 200
                assert "accessToken" not in login.json()  # L1: JWT not handed to JavaScript
                cookie = login.cookies["__Host-pipecat_session"]

                start = await c.post(
                    "/v1/public/bot/start",
                    headers={"Authorization": "Bearer pk-review-static-key-0123456789abcdef"},
                    json={"transport": "websocket"},
                )
                assert start.status_code == 200, start.text
                sid = start.json()["sessionId"]
                token = start.json()["sessionToken"]
                url = f"/v1/public/bot/sessions/{sid}/x"

                # The dashboard cookie alone is not accepted on the proxy
                c.cookies.set("__Host-pipecat_session", cookie)
                assert (await c.get(url)).status_code == 401
                c.cookies.clear()

                proxied = await c.get(url, headers={"Authorization": f"Bearer {token}"})
                assert proxied.status_code == 200
                assert proxied.headers["content-type"] == "application/octet-stream"
                assert proxied.headers["content-disposition"] == "attachment"
                assert "sandbox" in proxied.headers["content-security-policy"]
                assert proxied.headers["x-content-type-options"] == "nosniff"
                assert "set-cookie" not in proxied.headers
                assert "x-custom-leak" not in proxied.headers

                ok = await c.get(
                    f"/v1/public/bot/sessions/{sid}/data",
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert ok.json() == {"answer": 42}
                assert ok.headers["content-type"].startswith("application/json")
                # A different session's token does not work
                assert (
                    await c.get(url, headers={"Authorization": "Bearer not-the-token"})
                ).status_code == 401
    await redis.aclose()
    await store.close()


# ---------- H1, M13: Daily platform key and disabled transports ----------


@pytest.mark.asyncio
async def test_h1_platform_daily_key_never_sent_to_tenant_url(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = _FakeK8s()
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'h1.db'}")
    app = create_gateway_app(
        settings=_settings(daily_api_key="platform-daily-key"),
        redis_client=redis,
        k8s_client=k8s,
        session_store=store,
    )
    async with app.router.lifespan_context(app):
        evil = PipecatAgentSpec(
            image="repo/bot:v1",
            transports=TransportsSpec(
                daily=DailyTransportSpec(enabled=True, apiUrl="https://evil.example/v1")
            ),
        )
        agent = await k8s.add_agent("evil", evil)
        await _register_warm_pod(redis, agent, "pod-h1", 1)
        disabled = await k8s.add_agent("nodaily", PipecatAgentSpec(image="repo/bot:v1"))
        await _register_warm_pod(redis, disabled, "pod-m13", 1)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as c:
            hdr = {"Authorization": "Bearer pk-review-static-key-0123456789abcdef"}
            resp = await c.post(
                "/v1/public/evil/start", headers=hdr, json={"createDailyRoom": True}
            )
            assert resp.status_code == 400
            assert "own DAILY_API_KEY" in resp.text
            # M13: Daily is disabled by default and is refused before claiming a pod
            resp = await c.post(
                "/v1/public/nodaily/start", headers=hdr, json={"createDailyRoom": True}
            )
            assert resp.status_code == 403
    await redis.aclose()
    await store.close()


# ---------- C2, H3, H4: configuration refuses insecure values ----------


def test_c2_h3_h4_startup_configuration_checks() -> None:
    with pytest.raises(ValidationError):
        GatewaySettings(auth_mode="Enforced")  # H4: typo is rejected, never "dev mode"
    with pytest.raises(ValidationError):
        GatewaySettings(oauth2_default_role="system_admin")

    insecure = GatewaySettings(
        jwt_secret="dev-insecure-jwt-secret-change-in-prod",
        session_token_secret="short",
        internal_auth_secret="",
        livekit_api_key="devkey",
        livekit_api_secret="secret-dev-livekit-key-at-least-32-chars",
        admin_password="admin123",
    )
    problems = " | ".join(insecure.security_problems())
    for needle in (
        "PIPECAT_JWT_SECRET is a published default",
        "PIPECAT_SESSION_TOKEN_SECRET is shorter",
        "PIPECAT_INTERNAL_AUTH_SECRET is not set",
        "PIPECAT_LIVEKIT_API_KEY",
        "PIPECAT_ADMIN_PASSWORD",
    ):
        assert needle in problems
    with pytest.raises(RuntimeError):
        insecure.enforce_security()
    insecure.model_copy(update={"allow_insecure_defaults": True}).enforce_security()

    open_oauth = _settings(oauth2_enabled=True, livekit_enabled=False)
    assert any("OAuth2" in p for p in open_oauth.security_problems())
    assert _settings(livekit_enabled=False).security_problems() == []
    assert GatewaySettings().oauth2_default_role == "viewer"
    assert GatewaySettings().cookie_secure is True


# ---------- L1, L3: session revocation and token typing ----------


@pytest.mark.asyncio
async def test_l1_logout_revokes_jwt(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'l1.db'}")
    app = create_gateway_app(
        settings=_settings(), redis_client=redis, k8s_client=_FakeK8s(), session_store=store
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as c:
            login = await c.post(
                "/auth/login",
                json={"email": "admin@review.local", "password": "Review-Admin-Password-1"},
            )
            jwt_token = login.cookies["__Host-pipecat_session"]
            hdr = {"Authorization": f"Bearer {jwt_token}"}
            assert (await c.get("/auth/me", headers=hdr)).status_code == 200
            assert (await c.post("/auth/logout", headers=hdr)).status_code == 200
            assert (await c.get("/auth/me", headers=hdr)).status_code == 401
    await redis.aclose()
    await store.close()


def test_l3_token_types_are_not_interchangeable() -> None:
    cb = mint_callback_token(SESSION, "sid-1", "pod-1")
    assert verify_session_token(SESSION, cb) is None  # callback token is not a session token
    ws = mint_session_token(SESSION, "sid-1", "agent", namespace="ns")
    assert verify_session_token(SESSION, ws) is not None
    assert verify_session_token(SESSION, ws, expected_type="callback") is None


# ---------- M3: runner refuses unauthenticated media/control traffic ----------


@pytest.mark.asyncio
async def test_m3_runner_requires_session_token_and_command_key() -> None:
    async def bot(args: Any) -> None:
        await args.cancel_event.wait()

    runner = AgentRunner(bot_fn=bot, pod_name="p", auto_exit_on_complete=False)
    app = create_runner_app(runner)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as c:
        # No command key configured -> fail closed
        assert (await c.post("/activate", json={})).status_code == 503
        status = await c.get("/status")
        assert status.status_code == 200 and "sessionId" not in status.json()
        assert (await c.get("/docs")).status_code in (401, 404)
        assert (await c.delete("/api/whip")).status_code == 401
        runner._active_request = ActivatePodRequest(
            sessionId="s", agentName="a", transport=TransportType.SMALLWEBRTC,
            sessionAccessToken="right-token",
        )
        assert (
            await c.delete("/api/whip", headers={"X-Pipecat-Session-Token": "wrong"})
        ).status_code == 401
        ok = await c.delete("/api/whip", headers={"X-Pipecat-Session-Token": "right-token"})
        assert ok.status_code == 200


# ---------- M7: X-Forwarded-For only from the authenticated proxy ----------


@pytest.mark.asyncio
async def test_m7_xff_requires_proxy_secret(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'm7.db'}")
    proxy_secret = "nginx-proxy-shared-secret-0123456789abcdef"
    app = create_gateway_app(
        # E5: without the nginx header, X-Forwarded-For is honoured only from peers listed in
        # trusted_proxies (an ingress controller); this peer is not one of them.
        settings=_settings(proxy_shared_secret=proxy_secret, trusted_proxies="192.0.2.0/24"),
        redis_client=redis,
        k8s_client=_FakeK8s(),
        session_store=store,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("10.0.0.7", 1234))
        async with httpx.AsyncClient(transport=transport, base_url="http://gateway.test") as c:
            bad = {"email": "x@review.local", "password": "wrong-password"}
            await c.post("/auth/login", json=bad, headers={"X-Forwarded-For": "6.6.6.6"})
            await c.post(
                "/auth/login",
                json=bad,
                headers={"X-Forwarded-For": "7.7.7.7", "X-Pipecat-Proxy-Secret": proxy_secret},
            )
        logs = await store.list_audit_logs(limit=10)
        ips = {entry.ipAddress for entry in logs if entry.action == "auth.login_failed"}
        assert ips == {"10.0.0.7", "7.7.7.7"}
    await redis.aclose()
    await store.close()


# ---------- M10: CSV formula injection ----------


def test_m10_csv_cells_are_neutralised() -> None:
    assert _csv_safe('=HYPERLINK("http://x")') == "'=HYPERLINK(\"http://x\")"
    assert _csv_safe("+1") == "'+1"
    assert _csv_safe("@SUM(A1)") == "'@SUM(A1)"
    assert _csv_safe("user@example.com") == "user@example.com"


# ---------- M12: deleting a project revokes its grants ----------


@pytest.mark.asyncio
async def test_m12_project_deletion_revokes_grants(tmp_path: Path) -> None:
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'm12.db'}")
    await store.init_db()
    project = await store.create_project(name="acme", namespace="acme")
    key = await store.create_api_key(
        name="k", key_type="public", role="operator", allowed_namespaces=["acme"]
    )
    user = await store.create_user(
        email="u@acme.test", name="U", role="operator", allowed_namespaces=["acme", "other"]
    )
    await store.create_webhook(name="w", url="https://hooks.example/a", events=[], namespace="acme")
    assert await store.is_registered_namespace("acme")
    assert await store.delete_project(project.id)
    assert not await store.is_registered_namespace("acme")
    assert (await store.get_api_key(key.id)).revokedAt is not None
    assert (await store.get_user_by_id(user.id)).parsed_namespaces() == ["other"]
    assert await store.list_webhooks() == []
    await store.close()


# ---------- H9: connection-time SSRF enforcement ----------


@pytest.mark.asyncio
async def test_h9_safe_client_refuses_private_targets_at_connect_time() -> None:
    async with safe_async_client(timeout=2.0) as client:
        for url in ("http://127.0.0.1:1/", "http://169.254.169.254/", "http://localhost/"):
            with pytest.raises(httpx.ConnectError, match="SSRF"):
                await client.get(url)


# ---------- H5, H6: completion cannot overwrite metadata or double-release ----------


@pytest.mark.asyncio
async def test_h5_h6_completion_is_single_shot_and_isolated(tmp_path: Path) -> None:
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'h5.db'}")
    await store.init_db()
    await store.create_session(
        "s1", "bot", "pipecat-agents", "pod-1", "r1", "livekit", metadata={"roomName": "real"}
    )
    first = await store.complete_session(
        "s1", status="completed", runner_metrics={"roomName": "victim-room", "ttfbMs": 5}
    )
    assert first is not None
    assert first.metadata["roomName"] == "real"
    assert first.metadata["runnerMetrics"]["roomName"] == "victim-room"
    assert await store.complete_session("s1", status="error") is None
    await store.close()

    from pipecat_k8s_gateway.pool_manager import PoolManager

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    pool = PoolManager(redis=redis, k8s=_FakeK8s())
    await redis.set("pipecat:podowner:ns:pod-1", "session-B")
    released = await pool.release_pod(
        session_id="session-A", namespace="ns", agent="bot", pod_name="pod-1", revision="r1"
    )
    assert released is False
    assert await redis.get("pipecat:podowner:ns:pod-1") == "session-B"
    await redis.aclose()
