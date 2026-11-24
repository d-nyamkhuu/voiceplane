"""Tests for generic WebRTC: dynamic STUN/TURN, Secret ICE, WHIP, and external LiveKit."""

from __future__ import annotations

import asyncio
import json
import socket
import threading
import time
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import httpx
import jwt
import pytest
import uvicorn
from aiortc import RTCPeerConnection
from fastapi import FastAPI
from pipecat_k8s_common.auth import (
    runner_callback_key,
    runner_command_key,
    sign_internal_request,
)
from pipecat_k8s_common.constants import PodState, TransportType
from pipecat_k8s_common.crd import (
    LiveKitTransportSpec,
    PipecatAgentSpec,
    PoolCounts,
    SmallWebRTCTransportSpec,
    TransportsSpec,
    compute_revision,
)
from pipecat_k8s_common.models import (
    ActivatePodRequest,
    AgentResponse,
    PodSummary,
    SecretSetSummary,
    StartSessionRequest,
)
from pipecat_k8s_common.state import agent_revision_key, pod_meta_key, warm_pool_key
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_gateway.provider_registry import load_provider_catalog
from pipecat_k8s_gateway.transports.smallwebrtc import (
    fetch_dynamic_ice_servers,
    normalize_ice_servers,
    parse_ice_servers_from_mapping,
    resolve_session_ice_servers,
)
from pipecat_k8s_runner.server import AgentRunner, create_runner_app
from pipecat_k8s_runner.types import SmallWebRTCRunnerArguments

_MASTER = "webrtc-test-internal-master-secret-0123456789"


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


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


class _WebRtcFakeK8s(K8sControlPlane):
    def __init__(self) -> None:
        super().__init__(default_namespace="pipecat-agents")
        self.connected = True
        self.agents: dict[str, AgentResponse] = {}
        self.pods: dict[str, PodSummary] = {}
        self.secret_data: dict[tuple[str, str], dict[str, str]] = {}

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
        ns = namespace or self.default_namespace
        return [
            SecretSetSummary(name=name, namespace=s_ns, type="Opaque", keys=sorted(data.keys()))
            for (s_ns, name), data in self.secret_data.items()
            if ns in ("*", s_ns)
        ]

    async def get_secret_data(
        self,
        name: str,
        namespace: str | None = None,
        *,
        allow_external: bool = False,
    ) -> dict[str, str] | None:
        ns = namespace or self.default_namespace
        return self.secret_data.get((ns, name))


def test_webrtc_and_whip_transport_aliases() -> None:
    req1 = StartSessionRequest(transport="webrtc")  # type: ignore[arg-type]
    req2 = StartSessionRequest(transport="WHIP")  # type: ignore[arg-type]
    assert req1.transport == TransportType.SMALLWEBRTC
    assert req2.transport == TransportType.SMALLWEBRTC

    tr = TransportsSpec(default="webrtc")  # type: ignore[arg-type]
    assert tr.default == TransportType.SMALLWEBRTC


def test_normalize_and_parse_ice_servers_filters_unsafe_schemes() -> None:
    raw = {
        "v": {
            "iceServers": [
                {"url": "stun:stun.cloudflare.com:3478"},
                {
                    "urls": ["turn:relay.example.com:3478", "http://evil.example.com"],
                    "username": "u1",
                    "credential": "p1",
                },
                {"urls": "javascript:alert(1)"},
            ]
        }
    }
    norm = normalize_ice_servers(raw)
    assert norm == [
        {"urls": ["stun:stun.cloudflare.com:3478"]},
        {"urls": ["turn:relay.example.com:3478"], "username": "u1", "credential": "p1"},
    ]

    client_ice, internal_ice = parse_ice_servers_from_mapping(
        {
            "STUN_URLS": "stun:stun.l.google.com:19302, stun:stun.cloudflare.com:3478",
            "TURN_URLS": "turns:global.relay.metered.ca:443?transport=tcp",
            "TURN_USERNAME": "openrelay",
            "TURN_CREDENTIAL": "secret-pass",
            "WEBRTC_INTERNAL_ICE_SERVERS_JSON": '[{"urls":["turn:coturn.internal:3478"]}]',
        }
    )
    assert client_ice == [
        {"urls": ["stun:stun.l.google.com:19302", "stun:stun.cloudflare.com:3478"]},
        {
            "urls": ["turns:global.relay.metered.ca:443?transport=tcp"],
            "username": "openrelay",
            "credential": "secret-pass",
        },
    ]
    assert internal_ice == [{"urls": ["turn:coturn.internal:3478"]}]


@pytest.mark.asyncio
async def test_dynamic_ice_fetchers_for_free_and_third_party_providers() -> None:
    seen_requests: list[tuple[str, str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((request.method, str(request.url), dict(request.headers)))
        url = str(request.url)
        if "metered.live" in url:
            return httpx.Response(
                200,
                json=[
                    {"urls": "stun:stun.relay.metered.ca:80"},
                    {
                        "urls": "turn:global.relay.metered.ca:80",
                        "username": "metered-u",
                        "credential": "metered-p",
                    },
                ],
            )
        if "rtc.live.cloudflare.com" in url:
            return httpx.Response(
                200,
                json={
                    "iceServers": [
                        {
                            "urls": [
                                "stun:stun.cloudflare.com:3478",
                                "turn:turn.cloudflare.com:3478?transport=udp",
                            ],
                            "username": "cf-u",
                            "credential": "cf-p",
                        }
                    ]
                },
            )
        if "xirsys.net" in url:
            return httpx.Response(
                200,
                json={
                    "v": {
                        "iceServers": {
                            "username": "xir-u",
                            "credential": "xir-p",
                            "urls": ["turn:global.xirsys.net:3478"],
                        }
                    }
                },
            )
        if "api.twilio.com" in url:
            return httpx.Response(
                200,
                json={
                    "ice_servers": [
                        {
                            "url": "turn:global.turn.twilio.com:3478?transport=udp",
                            "username": "tw-u",
                            "credential": "tw-p",
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"iceServers": [{"urls": ["stun:custom.stun.example:3478"]}]},
        )

    mock_transport = httpx.MockTransport(handler)

    # 1. Metered.ca Open Relay
    metered = await fetch_dynamic_ice_servers(
        config={"METERED_APP_NAME": "myvoice", "METERED_API_KEY": "mkey123"},
        transport=mock_transport,
    )
    assert len(metered) == 2
    assert metered[1]["username"] == "metered-u"

    # 2. Cloudflare Realtime TURN
    cf = await fetch_dynamic_ice_servers(
        config={"CLOUDFLARE_TURN_KEY_ID": "cfkey1", "CLOUDFLARE_TURN_API_TOKEN": "cftok1"},
        transport=mock_transport,
    )
    assert cf[0]["username"] == "cf-u"
    assert "turn:turn.cloudflare.com:3478?transport=udp" in cf[0]["urls"]

    # 3. Xirsys
    xir = await fetch_dynamic_ice_servers(
        config={
            "XIRSYS_IDENT": "myident",
            "XIRSYS_SECRET": "mysec",
            "XIRSYS_CHANNEL": "voice-app",
        },
        transport=mock_transport,
    )
    assert xir[0]["username"] == "xir-u"

    # 4. Twilio NTS
    tw = await fetch_dynamic_ice_servers(
        config={
            "TWILIO_NTS_ENABLED": "true",
            "TWILIO_ACCOUNT_SID": "AC123",
            "TWILIO_AUTH_TOKEN": "twsec",
        },
        transport=mock_transport,
    )
    assert tw[0]["username"] == "tw-u"

    # 5. Custom HTTPS ICE URL with bearer token
    custom = await fetch_dynamic_ice_servers(
        credentials_url="https://ice.example.com/v1/credentials",
        config={"WEBRTC_ICE_API_KEY": "custom-tok"},
        transport=mock_transport,
    )
    assert custom == [{"urls": ["stun:custom.stun.example:3478"]}]

    # 6. SSRF guard blocks metadata / loopback when transport is not mocked
    with pytest.raises(ValueError, match="Blocked ICE credentials URL"):
        await fetch_dynamic_ice_servers(
            credentials_url="http://169.254.169.254/latest/meta-data/",
        )


@pytest.mark.asyncio
async def test_resolve_session_ice_servers_precedence() -> None:
    spec = PipecatAgentSpec(
        image="pipecat-k8s/runner-base:dev",
        transports=TransportsSpec(
            smallwebrtc=SmallWebRTCTransportSpec(
                iceServers=[{"urls": ["stun:crd.example:3478"]}],
                internalIceServers=[{"urls": ["turn:coturn.local:3478"]}],
            )
        ),
    )

    # Per-session request override wins for client, preserves split-horizon internal TURN
    client_ice, pod_ice = await resolve_session_ice_servers(
        spec=spec,
        default_ice_servers=[{"urls": ["stun:default.example:3478"]}],
        default_internal_ice_servers=[{"urls": ["stun:default.example:3478"]}],
        request_ice_servers=[{"urls": ["stun:stun.cloudflare.com:3478"]}],
    )
    assert client_ice == [{"urls": ["stun:stun.cloudflare.com:3478"]}]
    assert pod_ice == [{"urls": ["turn:coturn.local:3478"]}]


def test_provider_catalog_includes_generic_and_free_webrtc_providers() -> None:
    catalog = load_provider_catalog(include_introspected=False)
    transport_ids = {p["id"] for p in catalog if p["category"] == "transport"}
    assert {
        "generic-webrtc",
        "metered-turn",
        "cloudflare-turn",
        "xirsys",
        "twilio-nts",
        "livekit-cloud",
        "daily",
    }.issubset(transport_ids)


@pytest.mark.asyncio
async def test_whip_rfc9725_end_to_end_via_gateway_proxy(tmp_path: Path) -> None:
    ready = threading.Event()

    async def bot_fn(args: Any) -> None:
        if isinstance(args, SmallWebRTCRunnerArguments):
            ready.set()
            await args.cancel_event.wait()

    runner = AgentRunner(bot_fn=bot_fn, pod_name="whip-pod-1", auto_exit_on_complete=False)
    runner.command_key = runner_command_key(_MASTER, "pipecat-agents", "whip-pod-1")
    runner.callback_key = runner_callback_key(_MASTER, "pipecat-agents", "whip-pod-1")
    runner_app = create_runner_app(runner)
    runner_port = _free_port()
    srv = _UvicornThread(runner_app, runner_port)
    srv.start()

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = _WebRtcFakeK8s()
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'whip.db'}")

    settings = GatewaySettings(
        auth_mode="optional",
        internal_auth_secret=_MASTER,
        gateway_public_url="http://gateway.test",
        gateway_internal_url="http://gateway.test",
    )
    gw_app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=k8s, session_store=store
    )

    try:
        async with gw_app.router.lifespan_context(gw_app):
            # Store free STUN + custom TURN credentials in namespace Secret
            k8s.secret_data[("pipecat-agents", "my-free-turn")] = {
                "STUN_URLS": "stun:stun.cloudflare.com:3478",
                "TURN_URLS": "turn:global.relay.metered.ca:80",
                "TURN_USERNAME": "free-user",
                "TURN_CREDENTIAL": "free-pass",
            }
            spec = PipecatAgentSpec(
                image="pipecat-k8s/runner-base:dev",
                transports=TransportsSpec(
                    default=TransportType.SMALLWEBRTC,
                    smallwebrtc=SmallWebRTCTransportSpec(enabled=True, secretRef="my-free-turn"),
                ),
            )
            agent = await k8s.upsert_agent("webrtc-agent", spec)
            rev = agent.revision
            k8s.pods["whip-pod-1"] = PodSummary(
                name="whip-pod-1",
                namespace="pipecat-agents",
                agentName="webrtc-agent",
                revision=rev,
                state=PodState.WARM.value,
                podIp="127.0.0.1",
                ready=True,
                phase="Running",
            )
            await redis.set(agent_revision_key("pipecat-agents", "webrtc-agent"), rev)
            await redis.sadd(warm_pool_key("pipecat-agents", "webrtc-agent", rev), "whip-pod-1")
            await redis.set(
                pod_meta_key("pipecat-agents", "whip-pod-1"),
                json.dumps(
                    {
                        "podName": "whip-pod-1",
                        "namespace": "pipecat-agents",
                        "agentName": "webrtc-agent",
                        "revision": rev,
                        "podIp": "127.0.0.1",
                        "runnerPort": runner_port,
                    }
                ),
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gw_app), base_url="http://gateway.test"
            ) as client:
                # Start session using the friendly "webrtc" alias
                start_resp = await client.post(
                    "/v1/public/webrtc-agent/start",
                    json={"transport": "webrtc"},
                )
                assert start_resp.status_code == 200, start_resp.text
                data = start_resp.json()
                assert data["transport"] == "smallwebrtc"
                assert data["offerUrl"].endswith(f"/sessions/{data['sessionId']}/api/offer")
                assert data["whipUrl"].endswith(f"/sessions/{data['sessionId']}/api/whip")
                assert data["iceServers"] == [
                    {"urls": ["stun:stun.cloudflare.com:3478"]},
                    {
                        "urls": ["turn:global.relay.metered.ca:80"],
                        "username": "free-user",
                        "credential": "free-pass",
                    },
                ]

                # Real aiortc SDP offer sent via standard RFC 9725 WHIP POST
                pc = RTCPeerConnection()
                pc.createDataChannel("chat")
                pc.addTransceiver("audio", direction="sendrecv")
                offer = await pc.createOffer()
                await pc.setLocalDescription(offer)

                whip_path = data["whipUrl"].replace("http://gateway.test", "")
                # C3: the session proxy takes the per-session token as Bearer (never a cookie)
                session_auth = {"Authorization": f"Bearer {data['sessionToken']}"}
                no_token = await client.post(
                    whip_path,
                    content=pc.localDescription.sdp,
                    headers={"Content-Type": "application/sdp"},
                )
                assert no_token.status_code == 401
                whip_resp = await client.post(
                    whip_path,
                    content=pc.localDescription.sdp,
                    headers={"Content-Type": "application/sdp", **session_auth},
                )
                assert whip_resp.status_code == 201, whip_resp.text
                assert whip_resp.headers["content-type"].startswith("application/sdp")
                assert whip_resp.text.startswith("v=0")
                assert whip_resp.headers.get("etag")
                loc = whip_resp.headers.get("location", "")
                assert loc.startswith(
                    f"/v1/public/webrtc-agent/sessions/{data['sessionId']}/api/whip/"
                )
                links = whip_resp.headers.get_list("link")
                assert any(
                    "stun:stun.cloudflare.com:3478" in lk and 'rel="ice-server"' in lk
                    for lk in links
                )
                assert any("turn:global.relay.metered.ca:80" in lk for lk in links)

                assert await asyncio.to_thread(ready.wait, 5.0)

                # Trickle ICE RFC 8840 PATCH via rewritten Location header
                patch_resp = await client.patch(
                    loc,
                    content="a=ice-ufrag:test\r\na=mid:0\r\na=end-of-candidates\r\n",
                    headers={
                        "Content-Type": "application/trickle-ice-sdpfrag",
                        "If-Match": whip_resp.headers["etag"],
                        **session_auth,
                    },
                )
                assert patch_resp.status_code == 204, patch_resp.text

                # WHIP DELETE tears down session cleanly
                del_resp = await client.delete(loc, headers=session_auth)
                assert del_resp.status_code == 200
                await pc.close()
    finally:
        srv.stop()
        await store.close()
        await redis.aclose()


@pytest.mark.asyncio
async def test_per_agent_external_livekit_cloud_credentials(tmp_path: Path) -> None:
    captured_activate: dict[str, Any] = {}

    async def bot_fn(args: Any) -> None:
        await args.cancel_event.wait()

    runner = AgentRunner(bot_fn=bot_fn, pod_name="lk-ext-pod-1", auto_exit_on_complete=False)
    runner.command_key = runner_command_key(_MASTER, "pipecat-agents", "lk-ext-pod-1")
    orig_activate = runner.activate

    async def spy_activate(req: ActivatePodRequest) -> dict[str, Any]:
        captured_activate["req"] = req
        return await orig_activate(req)

    runner.activate = spy_activate  # type: ignore[method-assign]
    runner_app = create_runner_app(runner)
    runner_port = _free_port()
    srv = _UvicornThread(runner_app, runner_port)
    srv.start()

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = _WebRtcFakeK8s()
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'lkext.db'}")

    settings = GatewaySettings(auth_mode="optional", internal_auth_secret=_MASTER)
    gw_app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=k8s, session_store=store
    )

    try:
        async with gw_app.router.lifespan_context(gw_app):
            k8s.secret_data[("pipecat-agents", "livekit-cloud-creds")] = {
                "LIVEKIT_URL": "wss://my-free-project.livekit.cloud",
                "LIVEKIT_API_KEY": "APIextkey123",
                "LIVEKIT_API_SECRET": "ext-secret-value-at-least-32-chars-long",
            }
            spec = PipecatAgentSpec(
                image="pipecat-k8s/runner-base:dev",
                transports=TransportsSpec(
                    default=TransportType.LIVEKIT,
                    livekit=LiveKitTransportSpec(
                        enabled=True,
                        url="wss://my-free-project.livekit.cloud",
                        secretRef="livekit-cloud-creds",
                    ),
                ),
            )
            agent = await k8s.upsert_agent("lk-cloud-agent", spec)
            rev = agent.revision
            k8s.pods["lk-ext-pod-1"] = PodSummary(
                name="lk-ext-pod-1",
                namespace="pipecat-agents",
                agentName="lk-cloud-agent",
                revision=rev,
                state=PodState.WARM.value,
                podIp="127.0.0.1",
                ready=True,
                phase="Running",
            )
            await redis.set(agent_revision_key("pipecat-agents", "lk-cloud-agent"), rev)
            await redis.sadd(
                warm_pool_key("pipecat-agents", "lk-cloud-agent", rev), "lk-ext-pod-1"
            )
            await redis.set(
                pod_meta_key("pipecat-agents", "lk-ext-pod-1"),
                json.dumps(
                    {
                        "podName": "lk-ext-pod-1",
                        "namespace": "pipecat-agents",
                        "agentName": "lk-cloud-agent",
                        "revision": rev,
                        "podIp": "127.0.0.1",
                        "runnerPort": runner_port,
                    }
                ),
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=gw_app), base_url="http://gateway.test"
            ) as client:
                resp = await client.post(
                    "/v1/public/lk-cloud-agent/start",
                    json={"createLiveKitRoom": True},
                )
                assert resp.status_code == 200, resp.text
                data = resp.json()
                assert data["livekitUrl"] == "wss://my-free-project.livekit.cloud"
                decoded = jwt.decode(
                    data["livekitToken"],
                    "ext-secret-value-at-least-32-chars-long",
                    algorithms=["HS256"],
                )
                assert decoded["iss"] == "APIextkey123"
                assert captured_activate["req"].livekitUrl == "wss://my-free-project.livekit.cloud"
                async with httpx.AsyncClient() as runner_client:
                    unsigned = await runner_client.post(f"http://127.0.0.1:{runner_port}/stop")
                    assert unsigned.status_code == 401
                    stop_resp = await runner_client.post(
                        f"http://127.0.0.1:{runner_port}/stop",
                        headers=sign_internal_request(
                            runner.command_key, b"", method="POST", path="/stop"
                        ),
                    )
                    assert stop_resp.status_code == 200
    finally:
        srv.stop()
        await store.close()
        await redis.aclose()
