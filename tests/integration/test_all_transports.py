"""Unit and integration tests for SmallWebRTC, SIP, MOQ, Daily, and all 7 telephony transports,
including telephony WebSocket auth and the platform Daily key never reaching tenant URLs."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import pytest
from aiortc import RTCPeerConnection
from fastapi.testclient import TestClient
from gateway_profiles import STATIC_KEY_SETTINGS
from helm_render import helm_template, requires_helm, strong_secret
from starlette.websockets import WebSocketDisconnect
from voiceplane_common.constants import TELEPHONY_PROVIDERS, TransportType
from voiceplane_common.crd import DailyTransportSpec, TransportsSpec, VoiceAgentSpec
from voiceplane_common.models import ActivatePodRequest
from voiceplane_gateway.config import GatewaySettings
from voiceplane_gateway.db import SessionStore
from voiceplane_gateway.main import create_gateway_app
from voiceplane_gateway.transports.smallwebrtc import resolve_session_ice_servers
from voiceplane_gateway.transports.websocket import (
    build_telephony_webhook_response,
    extract_agent_from_telephony_frame,
)
from voiceplane_runner.server import AgentRunner
from voiceplane_runner.types import (
    MOQRunnerArguments,
    SIPRunnerArguments,
    SmallWebRTCRunnerArguments,
)


def test_all_seven_telephony_handshake_parsers() -> None:
    assert set(TELEPHONY_PROVIDERS) == {
        "twilio",
        "telnyx",
        "plivo",
        "exotel",
        "vonage",
        "jambonz",
        "genesys",
    }

    # 1. Twilio
    agent, data = extract_agent_from_telephony_frame(
        "twilio",
        {
            "event": "start",
            "streamSid": "MZ123",
            "start": {
                "streamSid": "MZ123",
                "callSid": "CA456",
                "customParameters": {"_pipecatCloudServiceHost": "voice-bot.acme"},
            },
        },
    )
    assert agent == "voice-bot"
    assert data["namespace"] == "acme"
    assert data["stream_id"] == "MZ123"

    # 2. Telnyx (base64 client_state)
    cs = base64.b64encode(json.dumps({"agent": "telnyx-bot"}).encode()).decode()
    agent, data = extract_agent_from_telephony_frame(
        "telnyx",
        {
            "event": "start",
            "stream_id": "str-1",
            "start": {"call_control_id": "cc-1", "client_state": cs},
        },
    )
    assert agent == "telnyx-bot"
    assert data["call_id"] == "cc-1"

    # 3. Plivo
    agent, data = extract_agent_from_telephony_frame(
        "plivo",
        {
            "event": "start",
            "start": {
                "streamId": "plv-1",
                "callId": "plv-call-1",
                "extra_headers": {"agent": "plivo-bot"},
            },
        },
    )
    assert agent == "plivo-bot"
    assert data["stream_id"] == "plv-1"

    # 4. Exotel
    agent, data = extract_agent_from_telephony_frame(
        "exotel",
        {
            "event": "start",
            "start": {
                "stream_sid": "exo-1",
                "call_sid": "exo-call-1",
                "custom_parameters": {"agentName": "exotel-bot"},
            },
        },
    )
    assert agent == "exotel-bot"
    assert data["call_id"] == "exo-call-1"

    # 5. Vonage
    agent, data = extract_agent_from_telephony_frame(
        "vonage",
        {
            "event": "websocket:connected",
            "content-type": "audio/l16;rate=16000",
            "call_uuid": "von-call-1",
            "headers": {"agent": "vonage-bot"},
        },
    )
    assert agent == "vonage-bot"
    assert data["call_id"] == "von-call-1"

    # 6. Jambonz
    agent, data = extract_agent_from_telephony_frame(
        "jambonz",
        {
            "type": "session:new",
            "call_sid": "jmb-1",
            "from": "+15550001111",
            "to": "+15550002222",
            "customerData": {"agent": "jambonz-bot"},
        },
    )
    assert agent == "jambonz-bot"
    assert data["call_id"] == "jmb-1"

    # 7. Genesys AudioHook
    agent, data = extract_agent_from_telephony_frame(
        "genesys",
        {
            "version": "2",
            "type": "open",
            "id": "gen-1",
            "seq": 1,
            "parameters": {
                "conversationId": "conv-1",
                "customParameters": {"agent": "genesys-bot"},
            },
        },
    )
    assert agent == "genesys-bot"
    assert data["call_id"] == "conv-1"


@pytest.mark.parametrize("provider", TELEPHONY_PROVIDERS)
def test_telephony_webhook_generation(provider: str) -> None:
    body, media_type = build_telephony_webhook_response(
        provider=provider,
        ws_url=f"wss://voice.example.com/ws/{provider}",
        agent_name="support-agent",
        token="tok-123",
        namespace="team-sales",
    )
    assert "support-agent" in body
    assert "team-sales" in body
    assert "support-agent.team-sales" in body
    assert "tok-123" in body
    if provider in ("twilio", "telnyx", "plivo", "exotel"):
        assert media_type == "application/xml"
        assert "<Response>" in body
        if provider != "exotel":
            assert "_pipecatCloudServiceHost" in body
    else:
        assert media_type == "application/json"
        parsed = json.loads(body)
        assert parsed


async def test_smallwebrtc_split_client_and_internal_ice_servers() -> None:
    spec = VoiceAgentSpec(image="voiceplane/runner-base:dev")
    client_default = [{"urls": ["turn:localhost:3478"]}]
    pod_default = [{"urls": ["turn:voiceplane-coturn.voiceplane-system.svc.cluster.local:3478"]}]
    client_ice, pod_ice = await resolve_session_ice_servers(
        spec=spec,
        default_ice_servers=client_default,
        default_internal_ice_servers=pod_default,
    )
    assert client_ice == client_default
    assert pod_ice == pod_default


async def test_runner_real_smallwebrtc_offer_and_trickle_ice() -> None:
    seen: dict[str, Any] = {}
    ready = asyncio.Event()

    async def bot_fn(args: Any) -> None:
        seen["is_sw"] = isinstance(args, SmallWebRTCRunnerArguments)
        seen["has_conn"] = args.webrtc_connection is not None
        ready.set()
        await args.cancel_event.wait()

    runner = AgentRunner(bot_fn=bot_fn, auto_exit_on_complete=False)
    await runner.run_prewarm()
    await runner.activate(
        ActivatePodRequest(
            sessionId="sw-sess-1",
            agentName="demo",
            transport=TransportType.SMALLWEBRTC,
            iceServers=[],
        )
    )

    client_pc = RTCPeerConnection()
    client_pc.createDataChannel("chat")
    client_pc.addTransceiver("audio", direction="sendrecv")
    offer = await client_pc.createOffer()
    await client_pc.setLocalDescription(offer)

    answer = await runner.handle_smallwebrtc_offer(
        {"sdp": client_pc.localDescription.sdp, "type": "offer"}
    )
    assert answer["type"] == "answer"
    assert answer["sdp"].startswith("v=0")
    assert answer.get("pc_id")

    await asyncio.wait_for(ready.wait(), timeout=5.0)
    assert seen == {"is_sw": True, "has_conn": True}

    # Test trickle ICE PATCH endpoint (RFC 8840 end-of-candidates empty candidate)
    patch_res = await runner.handle_smallwebrtc_patch(
        {
            "pc_id": answer["pc_id"],
            "candidates": [{"candidate": "", "sdpMid": "0", "sdpMLineIndex": 0}],
        }
    )
    assert patch_res["status"] == "ok"

    await client_pc.close()
    await runner.stop_active_session()


async def test_runner_sip_and_moq_activation() -> None:
    captured: list[Any] = []

    async def bot_fn(args: Any) -> None:
        captured.append(args)
        await args.cancel_event.wait()

    # SIP
    runner_sip = AgentRunner(bot_fn=bot_fn, auto_exit_on_complete=False)
    await runner_sip.run_prewarm()
    await runner_sip.activate(
        ActivatePodRequest(
            sessionId="sip-1",
            agentName="demo",
            transport=TransportType.SIP,
            sipUser="agent1",
            sipDomain="sip.example.com:5060",
            sipPassword="secret",
            sipTransport="udp",
            sipDialoutUri="sip:+15551234567@sip.example.com",
        )
    )
    await asyncio.sleep(0.05)
    assert len(captured) == 1
    assert isinstance(captured[0], SIPRunnerArguments)
    assert captured[0].user == "agent1"
    assert captured[0].domain == "sip.example.com:5060"
    assert captured[0].dialout_uri == "sip:+15551234567@sip.example.com"
    await runner_sip.stop_active_session()

    # MOQ
    runner_moq = AgentRunner(bot_fn=bot_fn, auto_exit_on_complete=False)
    await runner_moq.run_prewarm()
    await runner_moq.activate(
        ActivatePodRequest(
            sessionId="moq-1",
            agentName="demo",
            transport=TransportType.MOQ,
            moqRelayUrl="https://relay.example.com/moq",
            moqNamespace="voiceplane-demo-1",
            moqParticipantId="bot",
            moqPeerId="user",
            moqVerifySsl=False,
        )
    )
    await asyncio.sleep(0.05)
    assert len(captured) == 2
    assert isinstance(captured[1], MOQRunnerArguments)
    assert captured[1].relay_url == "https://relay.example.com/moq"
    assert captured[1].namespace == "voiceplane-demo-1"
    assert captured[1].verify_ssl is False
    await runner_moq.stop_active_session()


@requires_helm
def test_helm_renders_coturn_sip_moq_and_networkpolicy() -> None:
    redis_pw = strong_secret()
    out = helm_template(
        f"coturn.sharedSecret={strong_secret()}",
        "coturn.enabled=true",
        "coturn.allowClusterPeers=true",
        "coturn.service.type=NodePort",
        "coturn.service.nodePort=30478",
        "sip.enabled=true",
        "sip.service.type=NodePort",
        "sip.service.nodePort=30560",
        # SIP needs LiveKit's Redis routing, which livekit-server takes as literals.
        "livekit-server.livekit.redis.address=voiceplane-valkey:6379",
        f"livekit-server.livekit.redis.password={redis_pw}",
        f"redis.password={redis_pw}",
        "gateway.moqRelayUrl=https://relay.example.com/moq",
        "gateway.sipDefaultDomain=sip.example.com",
    ).stdout
    assert "voiceplane-coturn" in out
    assert "nodePort: 30478" in out
    assert "nodePort: 30560" in out
    assert "VOICEPLANE_MOQ_RELAY_URL" in out
    assert "VOICEPLANE_SIP_DEFAULT_DOMAIN" in out
    assert '"coturn"' in out
    assert '"livekit-sip"' in out
    assert '"moq-relay"' in out


# Security remediation, finding C-5.
def test_unauthenticated_telephony_ws_rejected(tmp_path: Path, k8s) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'c5.db'}")
    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="c5-jwt-secret-32-chars-minimum-ok",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=k8s, session_store=store
    )
    with (
        TestClient(app) as client,
        pytest.raises(WebSocketDisconnect) as exc_info,
        client.websocket_connect("/ws/twilio?agent=voice-bot"),
    ):
        pass
    assert exc_info.value.code == 1008


# Combined security review 2026-11-24, finding H1, M13.
async def test_platform_daily_key_never_sent_to_tenant_url(
    tmp_path: Path, gateway_app, asgi_client, register_warm_pod, k8s
) -> None:
    app = gateway_app(**STATIC_KEY_SETTINGS, daily_api_key="platform-daily-key")
    async with app.router.lifespan_context(app):
        evil = VoiceAgentSpec(
            image="repo/bot:v1",
            transports=TransportsSpec(
                daily=DailyTransportSpec(enabled=True, apiUrl="https://evil.example/v1")
            ),
        )
        for pod, agent in (
            ("pod-h1", await k8s.upsert_agent("evil", evil)),
            ("pod-m13", await k8s.upsert_agent("nodaily", VoiceAgentSpec(image="repo/bot:v1"))),
        ):
            await register_warm_pod(
                agent.namespace,
                agent.name,
                agent.revision,
                pod,
                pod_ip="127.0.0.1",
                runner_port=1,
                current=True,
            )
        async with asgi_client(app, base_url="http://gateway.test") as c:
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
