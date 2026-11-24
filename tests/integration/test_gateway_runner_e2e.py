"""End-to-end integration test exercising Gateway + Redis Lua Claim + Live Runner Pod."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from typing import Any

import fakeredis.aioredis
import httpx
import jwt
import pytest
import uvicorn
import websockets
from fastapi import FastAPI
from pipecat_k8s_common.auth import runner_callback_key, runner_command_key
from pipecat_k8s_common.constants import PodState, TransportType
from pipecat_k8s_common.crd import PipecatAgentSpec, PoolCounts, ScalingSpec, compute_revision
from pipecat_k8s_common.models import AgentResponse, PodSummary, SecretSetSummary
from pipecat_k8s_common.state import agent_revision_key, pod_meta_key, warm_pool_key
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_runner.server import AgentRunner, create_runner_app
from pipecat_k8s_runner.types import (
    LiveKitRunnerArguments,
    RunnerArguments,
    WebSocketRunnerArguments,
)
from prometheus_client import generate_latest


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class FakeK8sControlPlane(K8sControlPlane):
    """In-memory K8s control plane for fast, deterministic integration testing."""

    def __init__(self) -> None:
        super().__init__(default_namespace="pipecat-agents")
        self.connected = True
        self.agents: dict[str, AgentResponse] = {}
        self.pods: dict[str, PodSummary] = {}
        self.secrets: dict[str, SecretSetSummary] = {}

    async def list_agents(self, namespace: str | None = None) -> list[AgentResponse]:
        return list(self.agents.values())

    async def get_agent(self, name: str, namespace: str | None = None) -> AgentResponse | None:
        return self.agents.get(name)

    async def upsert_agent(
        self, name: str, spec: PipecatAgentSpec, namespace: str | None = None
    ) -> AgentResponse:
        rev = compute_revision(spec)
        resp = AgentResponse(
            name=name,
            namespace=namespace or self.default_namespace,
            revision=rev,
            phase="Ready",
            spec=spec,
            counts=PoolCounts(warm=1, total=1),
        )
        self.agents[name] = resp
        return resp

    async def list_pods(
        self, agent_name: str | None = None, namespace: str | None = None
    ) -> list[PodSummary]:
        return [p for p in self.pods.values() if not agent_name or p.agentName == agent_name]

    async def patch_pod_state(
        self,
        pod_name: str,
        state: PodState,
        namespace: str | None = None,
        session_id: str | None = None,
        cooldown_until: float | None = None,
    ) -> None:
        if pod_name in self.pods:
            self.pods[pod_name].state = state.value
            self.pods[pod_name].sessionId = session_id

    async def list_secrets(self, namespace: str | None = None) -> list[SecretSetSummary]:
        return list(self.secrets.values())


class _UvicornThread:
    def __init__(self, app: FastAPI, port: int) -> None:
        self.config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
        self.server = uvicorn.Server(self.config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> None:
        self.thread.start()
        deadline = time.time() + 10.0
        while not self.server.started and time.time() < deadline:
            time.sleep(0.05)

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=5.0)


@pytest.mark.asyncio
async def test_full_livekit_and_websocket_session_lifecycle(tmp_path) -> None:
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
    runner.command_key = runner_command_key(master_secret, "pipecat-agents", "pod-warm-1")
    runner.callback_key = runner_callback_key(master_secret, "pipecat-agents", "pod-warm-1")
    runner_app = create_runner_app(runner, register_routes_fn=register_routes)
    runner_port = _free_port()
    runner_srv = _UvicornThread(runner_app, runner_port)
    runner_srv.start()

    gateway_port = _free_port()
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    fake_k8s = FakeK8sControlPlane()
    db_path = tmp_path / "sessions.db"
    store = SessionStore(f"sqlite+aiosqlite:///{db_path}")

    lk_secret = "integration-test-livekit-secret-32-chars"
    settings = GatewaySettings(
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

    gateway_app = create_gateway_app(
        settings=settings,
        redis_client=fake_redis,
        k8s_client=fake_k8s,
        session_store=store,
    )
    gateway_srv = _UvicornThread(gateway_app, gateway_port)
    gateway_srv.start()

    try:
        assert prewarmed_flag["called"] is True

        spec = PipecatAgentSpec(
            image="repo/test-bot:v1",
            runnerPort=runner_port,
            scaling=ScalingSpec(minAgents=1, maxAgents=1, reusePolicy="Cooldown"),
            transports={"default": TransportType.LIVEKIT},
        )
        agent = await fake_k8s.upsert_agent("voice-bot", spec)
        rev = agent.revision
        fake_k8s.pods["pod-warm-1"] = PodSummary(
            name="pod-warm-1",
            namespace="pipecat-agents",
            agentName="voice-bot",
            revision=rev,
            state="warm",
            podIp="127.0.0.1",
            ready=True,
            phase="Running",
        )

        # Register the pre-warmed pod in Redis
        await fake_redis.set(agent_revision_key("pipecat-agents", "voice-bot"), rev)
        await fake_redis.set(
            pod_meta_key("pipecat-agents", "pod-warm-1"),
            json.dumps(
                {
                    "podName": "pod-warm-1",
                    "namespace": "pipecat-agents",
                    "agentName": "voice-bot",
                    "revision": rev,
                    "podIp": "127.0.0.1",
                    "runnerPort": runner_port,
                }
            ),
        )
        await fake_redis.sadd(warm_pool_key("pipecat-agents", "voice-bot", rev), "pod-warm-1")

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
                await ws.send("hello pipecat")
                echo_msg = json.loads(await ws.recv())
                assert echo_msg["echo"] == "hello pipecat"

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
            # serves them on the separate PIPECAT_METRICS_PORT listener only.
            metrics_resp = await client.get(f"{gw}/metrics")
            assert metrics_resp.status_code == 404
            metrics_text = generate_latest().decode("utf-8")
            assert "pipecat_gateway_sessions_started_total" in metrics_text
            assert "pipecat_gateway_rejected_429_total" in metrics_text
    finally:
        gateway_srv.stop()
        runner_srv.stop()
        await fake_redis.aclose()
        await store.close()
