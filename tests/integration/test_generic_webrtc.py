"""Tests for generic WebRTC: dynamic STUN/TURN, Secret ICE, WHIP, and external LiveKit."""

from __future__ import annotations

import asyncio
import threading
from typing import Any

import httpx
import jwt
import pytest
from aiortc import RTCPeerConnection
from voiceplane_common.auth import (
    runner_callback_key,
    runner_command_key,
    sign_internal_request,
)
from voiceplane_common.constants import PodState, TransportType
from voiceplane_common.crd import (
    LiveKitTransportSpec,
    SmallWebRTCTransportSpec,
    TransportsSpec,
    VoiceAgentSpec,
)
from voiceplane_common.models import (
    ActivatePodRequest,
    PodSummary,
    StartSessionRequest,
)
from voiceplane_gateway.provider_registry import load_provider_catalog
from voiceplane_gateway.transports.smallwebrtc import (
    fetch_dynamic_ice_servers,
    normalize_ice_servers,
    parse_ice_servers_from_mapping,
    resolve_session_ice_servers,
)
from voiceplane_runner.server import AgentRunner, create_runner_app
from voiceplane_runner.types import SmallWebRTCRunnerArguments

_MASTER = "webrtc-test-internal-master-secret-0123456789"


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


async def test_resolve_session_ice_servers_precedence() -> None:
    spec = VoiceAgentSpec(
        image="voiceplane/runner-base:dev",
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
    catalog = load_provider_catalog()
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


async def test_whip_rfc9725_end_to_end_via_gateway_proxy(
    gateway_app, asgi_client, k8s, live_server, register_warm_pod
) -> None:
    ready = threading.Event()

    async def bot_fn(args: Any) -> None:
        if isinstance(args, SmallWebRTCRunnerArguments):
            ready.set()
            await args.cancel_event.wait()

    runner = AgentRunner(bot_fn=bot_fn, pod_name="whip-pod-1", auto_exit_on_complete=False)
    runner.command_key = runner_command_key(_MASTER, "voiceplane-agents", "whip-pod-1")
    runner.callback_key = runner_callback_key(_MASTER, "voiceplane-agents", "whip-pod-1")
    runner_app = create_runner_app(runner)
    runner_port = live_server(runner_app)

    gw_app = gateway_app(
        auth_mode="optional",
        internal_auth_secret=_MASTER,
        gateway_public_url="http://gateway.test",
        gateway_internal_url="http://gateway.test",
    )

    async with gw_app.router.lifespan_context(gw_app):
        # Store free STUN + custom TURN credentials in namespace Secret
        k8s.secrets[("voiceplane-agents", "my-free-turn")] = {
            "STUN_URLS": "stun:stun.cloudflare.com:3478",
            "TURN_URLS": "turn:global.relay.metered.ca:80",
            "TURN_USERNAME": "free-user",
            "TURN_CREDENTIAL": "free-pass",
        }
        spec = VoiceAgentSpec(
            image="voiceplane/runner-base:dev",
            transports=TransportsSpec(
                default=TransportType.SMALLWEBRTC,
                smallwebrtc=SmallWebRTCTransportSpec(enabled=True, secretRef="my-free-turn"),
            ),
        )
        agent = await k8s.upsert_agent("webrtc-agent", spec)
        rev = agent.revision
        k8s.pods["whip-pod-1"] = PodSummary(
            name="whip-pod-1",
            namespace="voiceplane-agents",
            agentName="webrtc-agent",
            revision=rev,
            state=PodState.WARM.value,
            podIp="127.0.0.1",
            ready=True,
            phase="Running",
        )
        await register_warm_pod(
            "voiceplane-agents",
            "webrtc-agent",
            rev,
            "whip-pod-1",
            pod_ip="127.0.0.1",
            runner_port=runner_port,
            current=True,
        )

        async with asgi_client(gw_app, base_url="http://gateway.test") as client:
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
            assert loc.startswith(f"/v1/public/webrtc-agent/sessions/{data['sessionId']}/api/whip/")
            links = whip_resp.headers.get_list("link")
            assert any(
                "stun:stun.cloudflare.com:3478" in lk and 'rel="ice-server"' in lk for lk in links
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


async def test_per_agent_external_livekit_cloud_credentials(
    gateway_app, asgi_client, k8s, live_server, register_warm_pod
) -> None:
    captured_activate: dict[str, Any] = {}

    async def bot_fn(args: Any) -> None:
        await args.cancel_event.wait()

    runner = AgentRunner(bot_fn=bot_fn, pod_name="lk-ext-pod-1", auto_exit_on_complete=False)
    runner.command_key = runner_command_key(_MASTER, "voiceplane-agents", "lk-ext-pod-1")
    orig_activate = runner.activate

    async def spy_activate(req: ActivatePodRequest) -> dict[str, Any]:
        captured_activate["req"] = req
        return await orig_activate(req)

    runner.activate = spy_activate  # type: ignore[method-assign]
    runner_app = create_runner_app(runner)
    runner_port = live_server(runner_app)

    gw_app = gateway_app(auth_mode="optional", internal_auth_secret=_MASTER)

    async with gw_app.router.lifespan_context(gw_app):
        k8s.secrets[("voiceplane-agents", "livekit-cloud-creds")] = {
            "LIVEKIT_URL": "wss://my-free-project.livekit.cloud",
            "LIVEKIT_API_KEY": "APIextkey123",
            "LIVEKIT_API_SECRET": "ext-secret-value-at-least-32-chars-long",
        }
        spec = VoiceAgentSpec(
            image="voiceplane/runner-base:dev",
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
            namespace="voiceplane-agents",
            agentName="lk-cloud-agent",
            revision=rev,
            state=PodState.WARM.value,
            podIp="127.0.0.1",
            ready=True,
            phase="Running",
        )
        await register_warm_pod(
            "voiceplane-agents",
            "lk-cloud-agent",
            rev,
            "lk-ext-pod-1",
            pod_ip="127.0.0.1",
            runner_port=runner_port,
            current=True,
        )

        async with asgi_client(gw_app, base_url="http://gateway.test") as client:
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
