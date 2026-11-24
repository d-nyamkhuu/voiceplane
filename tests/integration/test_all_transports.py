"""Unit and integration tests for SmallWebRTC, SIP, MOQ, Daily, and all 7 telephony transports."""

from __future__ import annotations

import asyncio
import base64
import json
import subprocess
from typing import Any

import pytest
from aiortc import RTCPeerConnection
from pipecat_k8s_common.constants import TELEPHONY_PROVIDERS, TransportType
from pipecat_k8s_common.crd import PipecatAgentSpec
from pipecat_k8s_common.models import ActivatePodRequest
from pipecat_k8s_gateway.transports.smallwebrtc import (
    resolve_ice_servers,
    resolve_internal_ice_servers,
)
from pipecat_k8s_gateway.transports.websocket import (
    build_telephony_webhook_response,
    extract_agent_from_telephony_frame,
)
from pipecat_k8s_runner.server import AgentRunner
from pipecat_k8s_runner.types import (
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
    if provider in ("twilio", "telnyx", "plivo"):
        assert media_type == "application/xml"
        assert "<Response>" in body
        assert "_pipecatCloudServiceHost" in body
    else:
        assert media_type == "application/json"
        parsed = json.loads(body)
        assert parsed


def test_smallwebrtc_split_client_and_internal_ice_servers() -> None:
    spec = PipecatAgentSpec(image="pipecat-k8s/runner-base:dev")
    client_default = [{"urls": ["turn:localhost:3478"]}]
    pod_default = [{"urls": ["turn:pipecat-coturn.pipecat-system.svc.cluster.local:3478"]}]
    assert resolve_ice_servers(spec, client_default) == client_default
    assert resolve_internal_ice_servers(spec, pod_default) == pod_default


@pytest.mark.asyncio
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


@pytest.mark.asyncio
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
            moqNamespace="pipecat-demo-1",
            moqParticipantId="bot",
            moqPeerId="user",
            moqVerifySsl=False,
        )
    )
    await asyncio.sleep(0.05)
    assert len(captured) == 2
    assert isinstance(captured[1], MOQRunnerArguments)
    assert captured[1].relay_url == "https://relay.example.com/moq"
    assert captured[1].namespace == "pipecat-demo-1"
    assert captured[1].verify_ssl is False
    await runner_moq.stop_active_session()


def test_helm_renders_coturn_sip_moq_and_networkpolicy() -> None:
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
    cmd = [
        "helm",
        "template",
        "pipecat",
        "charts/pipecat-kubernetes",
        *client_side,
        "--set",
        "coturn.enabled=true",
        "--set",
        "coturn.allowClusterPeers=true",
        "--set",
        "coturn.service.type=NodePort",
        "--set",
        "livekitSip.enabled=true",
        "--set",
        "livekitSip.service.type=NodePort",
        "--set",
        "gateway.moqRelayUrl=https://relay.example.com/moq",
        "--set",
        "gateway.sipDefaultDomain=sip.example.com",
    ]
    out = subprocess.check_output(cmd, text=True)
    assert "pipecat-coturn" in out
    assert "nodePort: 30478" in out
    assert "nodePort: 30560" in out
    assert "PIPECAT_MOQ_RELAY_URL" in out
    assert "PIPECAT_SIP_DEFAULT_DOMAIN" in out
    assert '"coturn"' in out
    assert '"livekit-sip"' in out
    assert '"moq-relay"' in out
