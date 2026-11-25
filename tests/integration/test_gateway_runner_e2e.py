"""End-to-end tests exercising Gateway + Redis Lua Claim + Live Runner Pod, and the bearer-only
session proxy in front of the runner."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
import websockets
from fastapi import FastAPI, Response
from gateway_profiles import STATIC_KEY_SETTINGS
from prometheus_client import generate_latest
from voiceplane_common.auth import runner_callback_key, runner_command_key
from voiceplane_common.constants import TransportType
from voiceplane_common.crd import ScalingSpec, TransportsSpec, VoiceAgentSpec
from voiceplane_common.models import PodSummary
from voiceplane_runner.server import AgentRunner, create_runner_app
from voiceplane_runner.types import (
    LiveKitRunnerArguments,
    RunnerArguments,
    WebSocketRunnerArguments,
)


async def test_full_livekit_and_websocket_session_lifecycle(
    tmp_path, gateway_app, k8s, live_server, free_port, register_warm_pod
) -> None:
    prewarmed_flag = {"called": False}

    async def prewarm_hook() -> None:
        prewarmed_flag["called"] = True

    async def sample_bot(args: RunnerArguments) -> None:
        if isinstance(args, LiveKitRunnerArguments):
            await args.cancel_event.wait()
        elif isinstance(args, WebSocketRunnerArguments):
            await args.websocket.send_text(json.dumps({"ready": True, "sid": args.session_id}))
            msg = await args.websocket.receive_text()
            await args.websocket.send_text(json.dumps({"echo": msg}))

    def register_routes(app: FastAPI) -> None:
        @app.get("/ping")
        async def ping() -> dict[str, Any]:
            return {"pong": True}

    runner = AgentRunner(
        bot_fn=sample_bot,
        prewarm_fn=prewarm_hook,
        pod_name="pod-warm-1",
        reuse_policy="Cooldown",
        auto_exit_on_complete=False,
    )
    master_secret = "e2e-internal-master-secret-0123456789abcdef"
    # The operator injects keys derived for this one pod; never the master secret (C1).
    runner.command_key = runner_command_key(master_secret, "voiceplane-agents", "pod-warm-1")
    runner.callback_key = runner_callback_key(master_secret, "voiceplane-agents", "pod-warm-1")
    runner_app = create_runner_app(runner, register_routes_fn=register_routes)
    runner_port = live_server(runner_app)

    gateway_port = free_port
    lk_secret = "integration-test-livekit-secret-32-chars"
    gw_app = gateway_app(
        public_api_keys="pub-key-1",
        private_api_keys="priv-key-1",
        session_token_secret="ws-hmac-secret",
        internal_auth_secret=master_secret,
        gateway_public_url=f"http://127.0.0.1:{gateway_port}",
        gateway_internal_url=f"http://127.0.0.1:{gateway_port}",
        livekit_url="ws://127.0.0.1:7880",
        livekit_internal_url="ws://127.0.0.1:7880",
        livekit_api_key="lk-test-key",
        livekit_api_secret=lk_secret,
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    live_server(gw_app, gateway_port)

    assert prewarmed_flag["called"] is True

    spec = VoiceAgentSpec(
        image="repo/test-bot:v1",
        runnerPort=runner_port,
        scaling=ScalingSpec(minAgents=1, maxAgents=1, reusePolicy="Cooldown"),
        transports={"default": TransportType.LIVEKIT},
    )
    agent = await k8s.upsert_agent("voice-bot", spec)
    rev = agent.revision
    k8s.pods["pod-warm-1"] = PodSummary(
        name="pod-warm-1",
        namespace="voiceplane-agents",
        agentName="voice-bot",
        revision=rev,
        state="warm",
        podIp="127.0.0.1",
        ready=True,
        phase="Running",
    )

    # Register the pre-warmed pod in Redis
    await register_warm_pod(
        "voiceplane-agents",
        "voice-bot",
        rev,
        "pod-warm-1",
        pod_ip="127.0.0.1",
        runner_port=runner_port,
        current=True,
    )

    gw = f"http://127.0.0.1:{gateway_port}"
    async with httpx.AsyncClient(timeout=10.0) as client:
        # 1. Auth enforcement check
        unauth = await client.post(f"{gw}/v1/public/voice-bot/start", json={})
        assert unauth.status_code == 401

        # 2. Start LiveKit session on pre-warmed pod
        start_resp = await client.post(
            f"{gw}/v1/public/voice-bot/start",
            headers={"Authorization": "Bearer pub-key-1"},
            json={"createLiveKitRoom": True, "body": {"user": "alice"}},
        )
        assert start_resp.status_code == 200, start_resp.text
        data = start_resp.json()
        session_id = data["sessionId"]
        assert data["transport"] == "livekit"
        assert data["podName"] == "pod-warm-1"
        assert data["livekitUrl"] == "ws://127.0.0.1:7880"
        decoded = jwt.decode(data["livekitToken"], lk_secret, algorithms=["HS256"])
        assert decoded["video"]["room"] == data["roomName"]

        # 3. Concurrency ceiling check -> HTTP 429
        sat_resp = await client.post(
            f"{gw}/v1/public/voice-bot/start",
            headers={"Authorization": "Bearer pub-key-1"},
            json={"createLiveKitRoom": True},
        )
        assert sat_resp.status_code == 429

        # 4. Per-session HTTP proxy check
        ping_resp = await client.get(
            f"{gw}/v1/public/voice-bot/sessions/{session_id}/ping",
            headers={"Authorization": "Bearer pub-key-1"},
        )
        assert ping_resp.status_code == 200
        assert ping_resp.json() == {"pong": True}

        # 5. Stop LiveKit session via Private API -> returns pod to Cooldown warm pool
        stop_resp = await client.post(
            f"{gw}/v1/sessions/{session_id}/stop",
            headers={"Authorization": "Bearer priv-key-1"},
        )
        assert stop_resp.status_code == 200
        await asyncio.sleep(0.2)

        # Pod is automatically back in Cooldown warm pool -> claim it for WebSocket session
        ws_start = await client.post(
            f"{gw}/v1/public/voice-bot/start",
            headers={"Authorization": "Bearer pub-key-1"},
            json={"transport": "websocket"},
        )
        assert ws_start.status_code == 200, ws_start.text
        ws_data = ws_start.json()
        assert ws_data["wsUrl"].startswith(f"ws://127.0.0.1:{gateway_port}/ws/session/")

        async with websockets.connect(ws_data["wsUrl"]) as ws:
            ready_msg = json.loads(await ws.recv())
            assert ready_msg["ready"] is True
            await ws.send("hello voiceplane")
            echo_msg = json.loads(await ws.recv())
            assert echo_msg["echo"] == "hello voiceplane"

        # Verify one-time token replay is rejected
        with pytest.raises(websockets.InvalidStatus):
            async with websockets.connect(ws_data["wsUrl"]):
                pass

        # Verify sessions ledger recorded both sessions
        sessions_resp = await client.get(
            f"{gw}/v1/sessions",
            headers={"Authorization": "Bearer priv-key-1"},
        )
        assert sessions_resp.status_code == 200
        assert len(sessions_resp.json()) == 2

        # Metrics are recorded, but never served on the public port (M6): production
        # serves them on the separate VOICEPLANE_METRICS_PORT listener only.
        metrics_resp = await client.get(f"{gw}/metrics")
        assert metrics_resp.status_code == 404
        metrics_text = generate_latest().decode("utf-8")
        assert "voiceplane_gateway_sessions_started_total" in metrics_text
        assert "voiceplane_gateway_rejected_429_total" in metrics_text


# Combined security review 2026-11-24, finding C3.
async def test_session_proxy_is_bearer_only_and_neutralises_html(
    tmp_path: Path, gateway_app, asgi_client, live_server, register_warm_pod, k8s
) -> None:
    upstream = FastAPI()

    @upstream.post("/activate")
    async def activate() -> dict[str, bool]:
        return {"ok": True}

    @upstream.get("/x")
    async def evil() -> Response:
        resp = Response("<script>fetch('/v1/api-keys')</script>", media_type="text/html")
        resp.set_cookie("voiceplane_session", "attacker-jwt")
        resp.headers["X-Custom-Leak"] = "1"
        return resp

    @upstream.get("/data")
    async def data() -> dict[str, int]:
        return {"answer": 42}

    port = live_server(upstream)
    app = gateway_app(**STATIC_KEY_SETTINGS)
    spec = VoiceAgentSpec(
        image="repo/bot:v1",
        runnerPort=port,
        transports=TransportsSpec(default=TransportType.WEBSOCKET),
    )
    async with app.router.lifespan_context(app):
        agent = await k8s.upsert_agent("bot", spec)
        await register_warm_pod(
            agent.namespace,
            agent.name,
            agent.revision,
            "pod-c3",
            pod_ip="127.0.0.1",
            runner_port=port,
            current=True,
        )
        async with asgi_client(app, base_url="http://gateway.test") as c:
            login = await c.post(
                "/auth/login",
                json={"email": "admin@review.local", "password": "Review-Admin-Password-1"},
            )
            assert login.status_code == 200
            assert "accessToken" not in login.json()  # L1: JWT not handed to JavaScript
            cookie = login.cookies["__Host-voiceplane_session"]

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
            c.cookies.set("__Host-voiceplane_session", cookie)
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
