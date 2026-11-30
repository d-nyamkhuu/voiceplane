"""Shared cluster E2E verification helpers for non-LiveKit transports & failure injection.

Used by both ``tests/e2e/test_kind_enterprise.py`` (local ``kind`` cluster) and
``tests/e2e/test_cloud_enterprise.py`` (GKE / EKS 3-node clusters) so every
real-cluster E2E run validates:

- Non-LiveKit transports through real Nginx -> Gateway -> Runner:
  1. Direct WebSocket proxy (text + binary audio frames + single-use token replay block)
  2. Twilio Media Streams (webhook TwiML -> single-use WS stream -> Runner pod)
  3. SmallWebRTC offer/answer signaling (+ Coturn ephemeral TURN credentials when enabled)
- Failure-injection & zero-downtime lifecycle:
  4. Active-call ``PodDisruptionBudget`` (``pdb.activeAgents``) rejecting pod eviction (429)
  5. Abrupt runner pod crash (``--force --grace-period=0``) -> reaper + webhook + warm refill
  6. ``reusePolicy: Cooldown`` serving two consecutive sessions on the same pod
  7. Operator leader-election Lease failover (when ``operator.replicas >= 2``)
  8. Gateway rolling update (``drain.py``) keeping a live proxied WebSocket call uninterrupted
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import subprocess
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Any

import httpx
import pytest
import websockets
from aiortc import RTCPeerConnection

# Multi-transport inline bot deployed onto real Runner pods via POST /v1/agents.
# Handles WebSocketRunnerArguments (both direct WS and Twilio Media Streams) as well as
# SmallWebRTCRunnerArguments (signaling handled natively by voiceplane_runner /api/offer).
_INLINE_MULTI_TRANSPORT_BOT = '''"""Multi-transport & lifecycle E2E bot (WS/Twilio/WebRTC)."""

from __future__ import annotations

import json
from typing import Any

from voiceplane_runner.types import SmallWebRTCRunnerArguments, WebSocketRunnerArguments

_POD_CALL_COUNT = 0


async def bot(runner_args: Any) -> None:
    global _POD_CALL_COUNT
    _POD_CALL_COUNT += 1
    call_num = _POD_CALL_COUNT

    if isinstance(runner_args, WebSocketRunnerArguments):
        ws = runner_args.websocket
        transport_type = str(getattr(runner_args, "transport_type", "") or "")
        if transport_type == "twilio":
            from pipecat.runner.utils import parse_telephony_websocket

            detected, parsed = await parse_telephony_websocket(ws)
            stream_sid = parsed.stream_id or ""
            call_sid = parsed.call_id or ""
            await ws.send_text(
                json.dumps(
                    {
                        "event": "mark",
                        "streamSid": stream_sid,
                        "mark": {
                            "name": (
                                f"bot-ready:{detected}:{runner_args.session_id}:"
                                f"{call_sid}:{call_num}"
                            ),
                        },
                    }
                )
            )
            while not runner_args.cancel_event.is_set():
                msg = await ws.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                text = msg.get("text")
                if not text:
                    continue
                try:
                    evt = json.loads(text)
                except Exception:
                    continue
                if evt.get("event") == "media":
                    await ws.send_text(
                        json.dumps(
                            {
                                "event": "media",
                                "streamSid": stream_sid,
                                "media": {"payload": evt.get("media", {}).get("payload", "")},
                            }
                        )
                    )
                elif evt.get("event") == "stop":
                    break
            return

        await ws.send_text(
            json.dumps(
                {
                    "event": "ready",
                    "sessionId": runner_args.session_id,
                    "callCount": call_num,
                }
            )
        )
        while not runner_args.cancel_event.is_set():
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if text := msg.get("text"):
                await ws.send_text(
                    json.dumps(
                        {
                            "echo": text,
                            "sessionId": runner_args.session_id,
                            "callCount": call_num,
                        }
                    )
                )
            elif raw := msg.get("bytes"):
                await ws.send_bytes(raw)
        return

    if isinstance(runner_args, SmallWebRTCRunnerArguments):
        await runner_args.cancel_event.wait()
        return

    await runner_args.cancel_event.wait()
'''


async def _kubectl_async(
    *args: str, check: bool = True, stdin_text: str | None = None
) -> subprocess.CompletedProcess[str]:
    return await asyncio.to_thread(
        subprocess.run,
        ["kubectl", *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        check=check,
    )


def _rewrite_ws_url(gateway_url: str, returned_ws_url: str) -> str:
    """Route a returned ws(s):// URL through ``gateway_url`` while preserving path + query."""
    gw = urllib.parse.urlparse(gateway_url)
    ret = urllib.parse.urlparse(returned_ws_url)
    scheme = "wss" if gw.scheme == "https" else "ws"
    return urllib.parse.urlunparse((scheme, gw.netloc, ret.path, ret.params, ret.query, ""))


async def _admin_headers(client: httpx.AsyncClient, admin_password: str) -> dict[str, str]:
    resp = await client.post(
        "/auth/login",
        json={"email": "admin@voiceplane.local", "password": admin_password},
    )
    assert resp.status_code == 200, resp.text
    tok = resp.cookies.get("voiceplane_session") or resp.cookies.get("__Host-voiceplane_session")
    assert tok, f"No session cookie in {resp.cookies}"
    return {"Authorization": f"Bearer {tok}"}


async def _create_public_key(
    client: httpx.AsyncClient, hdrs: dict[str, str], name: str, agents_ns: str
) -> tuple[str, dict[str, str]]:
    r = await client.post(
        "/v1/api-keys",
        json={
            "name": name,
            "keyType": "public",
            "role": "operator",
            "allowedNamespaces": [agents_ns],
        },
        headers=hdrs,
    )
    assert r.status_code == 200, r.text
    data = r.json()
    return str(data["id"]), {"Authorization": f"Bearer {data['key']}"}


async def _deploy_and_wait_warm(
    client: httpx.AsyncClient,
    hdrs: dict[str, str],
    *,
    agent_name: str,
    agents_ns: str,
    runner_image: str,
    spec_overrides: dict[str, Any] | None = None,
    min_agents: int = 1,
    timeout: float = 150.0,
) -> list[str]:
    spec: dict[str, Any] = {
        "image": runner_image,
        "agentProfile": "agent-1x",
        "scaling": {"minAgents": min_agents, "maxAgents": max(3, min_agents + 1)},
        "transports": {
            "default": "websocket",
            "websocket": {"enabled": True, "telephonyProviders": ["twilio"]},
            "smallwebrtc": {"enabled": True},
        },
    }
    if spec_overrides:
        spec.update(spec_overrides)

    deploy = await client.post(
        "/v1/agents",
        json={
            "name": agent_name,
            "namespace": agents_ns,
            "botCode": _INLINE_MULTI_TRANSPORT_BOT,
            "spec": spec,
        },
        headers=hdrs,
    )
    assert deploy.status_code == 200, deploy.text

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        res = await _kubectl_async(
            "-n",
            agents_ns,
            "get",
            "pods",
            "-l",
            f"voiceplane.io/agent={agent_name},voiceplane.io/state=warm",
            "-o",
            "jsonpath={.items[*].metadata.name}",
            check=False,
        )
        warm = [p for p in res.stdout.split() if p.strip()]
        if len(warm) >= min_agents:
            return warm
        await asyncio.sleep(2.0)

    pods = (await _kubectl_async("-n", agents_ns, "get", "pods", "-o", "wide", check=False)).stdout
    raise AssertionError(f"Agent '{agent_name}' never reached {min_agents} warm pods:\n{pods}")


async def _wait_session_terminal(
    client: httpx.AsyncClient, hdrs: dict[str, str], session_id: str, timeout: float = 45.0
) -> dict[str, Any]:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    last: dict[str, Any] = {}
    while loop.time() < deadline:
        r = await client.get(f"/v1/sessions/{session_id}", headers=hdrs)
        if r.status_code == 200:
            last = r.json()
            if last.get("status") in ("completed", "error", "cancelled", "timeout"):
                return last
        await asyncio.sleep(1.0)
    raise AssertionError(f"Session {session_id} stayed non-terminal after {timeout}s: {last}")


# ---------------------------------------------------------------------------
# High #2: Non-LiveKit Transports through real Nginx -> Gateway -> Runner
# ---------------------------------------------------------------------------


async def verify_websocket_proxy_transport(
    *,
    gateway_url: str,
    agents_ns: str,
    runner_image: str,
    admin_password: str,
) -> None:
    """Real WebSocket text + binary audio proxy + single-use token replay rejection."""
    agent_name = "e2e-ws-proxy-bot"
    async with httpx.AsyncClient(base_url=gateway_url, timeout=30.0) as client:
        hdrs = await _admin_headers(client, admin_password)
        pub_id, pub_hdrs = await _create_public_key(client, hdrs, "e2e-ws-pub", agents_ns)
        try:
            await _deploy_and_wait_warm(
                client,
                hdrs,
                agent_name=agent_name,
                agents_ns=agents_ns,
                runner_image=runner_image,
            )

            start_r = await client.post(
                f"/v1/public/{agent_name}/start?namespace={agents_ns}",
                json={"transport": "websocket"},
                headers=pub_hdrs,
            )
            assert start_r.status_code == 200, start_r.text
            started = start_r.json()
            sid = started["sessionId"]
            ws_url = _rewrite_ws_url(gateway_url, started["wsUrl"])

            async with websockets.connect(ws_url, open_timeout=15) as ws:
                ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                assert ready["event"] == "ready"
                assert ready["sessionId"] == sid

                # Text frame round-trip
                await ws.send("hello-voiceplane-ws")
                echoed = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                assert echoed["echo"] == "hello-voiceplane-ws"
                assert echoed["sessionId"] == sid

                # Binary PCM audio frame round-trip (1600 bytes = 50ms @ 16kHz PCM16)
                pcm_frame = bytes(range(256)) * 4
                await ws.send(pcm_frame)
                rx_bytes = await asyncio.wait_for(ws.recv(), timeout=10)
                assert rx_bytes == pcm_frame

                # Single-use WS token replay must be rejected (close 1008 or handshake failure)
                replay_blocked = False
                try:
                    async with websockets.connect(ws_url, open_timeout=5) as ws2:
                        await asyncio.wait_for(ws2.recv(), timeout=5)
                except Exception:
                    replay_blocked = True
                assert replay_blocked, "Replayed single-use WS session token was accepted!"

            term = await _wait_session_terminal(client, hdrs, sid)
            assert term["status"] in ("completed", "cancelled", "error")
        finally:
            await client.delete(f"/v1/agents/{agent_name}?namespace={agents_ns}", headers=hdrs)
            await client.delete(f"/v1/api-keys/{pub_id}", headers=hdrs)


async def verify_twilio_media_streams_transport(
    *,
    gateway_url: str,
    agents_ns: str,
    runner_image: str,
    admin_password: str,
) -> None:
    """Twilio webhook -> TwiML <Stream> -> single-use /ws/twilio -> Runner pod media echo."""
    agent_name = "e2e-twilio-ms-bot"
    async with httpx.AsyncClient(base_url=gateway_url, timeout=30.0) as client:
        hdrs = await _admin_headers(client, admin_password)
        pub_id, pub_hdrs = await _create_public_key(client, hdrs, "e2e-twilio-pub", agents_ns)
        try:
            await _deploy_and_wait_warm(
                client,
                hdrs,
                agent_name=agent_name,
                agents_ns=agents_ns,
                runner_image=runner_image,
            )

            wh = await client.post(
                f"/v1/public/webhooks/{agents_ns}/{agent_name}/twilio",
                headers=pub_hdrs,
            )
            assert wh.status_code == 200, wh.text
            assert "xml" in (wh.headers.get("content-type") or "").lower()

            root = ET.fromstring(wh.text)
            stream_el = root.find(".//Stream")
            assert stream_el is not None, f"TwiML missing <Stream>: {wh.text}"
            raw_stream_url = stream_el.attrib["url"]
            params = {
                p.attrib["name"]: p.attrib["value"]
                for p in stream_el.findall("Parameter")
                if "name" in p.attrib and "value" in p.attrib
            }
            assert params.get("agent") == agent_name
            assert params.get("token"), f"TwiML <Stream> missing auth token parameter: {wh.text}"

            ws_url = _rewrite_ws_url(gateway_url, raw_stream_url)
            mulaw_payload = base64.b64encode(b"\xff" * 160).decode("ascii")
            stream_sid = "MZ_E2E_TWILIO_1"
            call_sid = "CA_E2E_TWILIO_1"
            account_sid = "AC_E2E_TWILIO_TEST"

            async with websockets.connect(ws_url, open_timeout=15) as ws:
                await ws.send(
                    json.dumps({"event": "connected", "protocol": "Call", "version": "1.0.0"})
                )
                await ws.send(
                    json.dumps(
                        {
                            "event": "start",
                            "sequenceNumber": "1",
                            "streamSid": stream_sid,
                            "start": {
                                "streamSid": stream_sid,
                                "accountSid": account_sid,
                                "callSid": call_sid,
                                "tracks": ["inbound"],
                                "mediaFormat": {
                                    "encoding": "audio/x-mulaw",
                                    "sampleRate": 8000,
                                    "channels": 1,
                                },
                                "customParameters": params,
                            },
                        }
                    )
                )
                ready_evt = json.loads(await asyncio.wait_for(ws.recv(), timeout=20))
                assert ready_evt["event"] == "mark"
                assert ready_evt["streamSid"] == stream_sid
                assert "bot-ready:twilio:" in ready_evt["mark"]["name"]
                assert call_sid in ready_evt["mark"]["name"]

                await ws.send(
                    json.dumps(
                        {
                            "event": "media",
                            "sequenceNumber": "2",
                            "streamSid": stream_sid,
                            "media": {
                                "track": "inbound",
                                "chunk": "1",
                                "timestamp": "5",
                                "payload": mulaw_payload,
                            },
                        }
                    )
                )
                media_echo = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                assert media_echo["event"] == "media"
                assert media_echo["streamSid"] == stream_sid
                assert media_echo["media"]["payload"] == mulaw_payload

                await ws.send(
                    json.dumps(
                        {
                            "event": "stop",
                            "sequenceNumber": "3",
                            "streamSid": stream_sid,
                            "stop": {"accountSid": account_sid, "callSid": call_sid},
                        }
                    )
                )
        finally:
            await client.delete(f"/v1/agents/{agent_name}?namespace={agents_ns}", headers=hdrs)
            await client.delete(f"/v1/api-keys/{pub_id}", headers=hdrs)


async def verify_smallwebrtc_signaling_and_turn(
    *,
    gateway_url: str,
    agents_ns: str,
    release_ns: str,
    runner_image: str,
    admin_password: str,
) -> None:
    """SmallWebRTC real aiortc SDP offer/answer through Nginx -> Gateway -> Runner + TURN check."""
    agent_name = "e2e-webrtc-bot"
    async with httpx.AsyncClient(base_url=gateway_url, timeout=30.0) as client:
        hdrs = await _admin_headers(client, admin_password)
        pub_id, pub_hdrs = await _create_public_key(client, hdrs, "e2e-webrtc-pub", agents_ns)
        pc = RTCPeerConnection()
        try:
            await _deploy_and_wait_warm(
                client,
                hdrs,
                agent_name=agent_name,
                agents_ns=agents_ns,
                runner_image=runner_image,
                spec_overrides={
                    "transports": {"default": "smallwebrtc", "smallwebrtc": {"enabled": True}}
                },
            )

            start_r = await client.post(
                f"/v1/public/{agent_name}/start?namespace={agents_ns}",
                json={"transport": "smallwebrtc"},
                headers=pub_hdrs,
            )
            assert start_r.status_code == 200, start_r.text
            started = start_r.json()
            sid = started["sessionId"]
            session_token = started.get("sessionToken")
            assert session_token, f"Missing sessionToken in start response: {started}"
            offer_path = urllib.parse.urlparse(started["offerUrl"]).path

            # If Coturn is deployed in this cluster, verify ephemeral TURN credentials were minted
            coturn_check = await _kubectl_async(
                "-n", release_ns, "get", "deploy", "voiceplane-coturn", check=False
            )
            if coturn_check.returncode == 0:
                ice = started.get("iceServers") or []
                turn_entries = [
                    srv
                    for srv in ice
                    if any(
                        str(u).startswith(("turn:", "turns:"))
                        for u in (
                            srv["urls"] if isinstance(srv.get("urls"), list) else [srv.get("urls")]
                        )
                    )
                ]
                assert turn_entries, f"Coturn enabled but no TURN entry in iceServers: {ice}"
                assert turn_entries[0].get("username") and turn_entries[0].get("credential")

            # Generate a genuine WebRTC SDP offer with an audio transceiver via aiortc
            pc.addTransceiver("audio", direction="sendrecv")
            offer = await pc.createOffer()
            await pc.setLocalDescription(offer)
            offer_payload = {"sdp": pc.localDescription.sdp, "type": pc.localDescription.type}

            # Unauthenticated POST to /api/offer must be refused (401)
            unauth = await client.post(offer_path, json=offer_payload)
            assert unauth.status_code == 401, f"Expected 401 without sessionToken: {unauth.text}"

            # Authenticated POST with sessionToken returns a genuine SDP answer from the Runner pod
            ans_r = await client.post(
                offer_path,
                json=offer_payload,
                headers={"Authorization": f"Bearer {session_token}"},
            )
            assert ans_r.status_code == 200, f"SmallWebRTC /api/offer failed: {ans_r.text}"
            ans = ans_r.json()
            assert ans.get("type") == "answer"
            assert "v=0" in ans.get("sdp", "") and "m=audio" in ans.get("sdp", "")
            assert ans.get("pc_id"), f"Expected pc_id in SmallWebRTC answer: {ans}"

            stop_r = await client.post(
                f"/v1/sessions/{sid}/stop?namespace={agents_ns}", headers=hdrs
            )
            assert stop_r.status_code == 200, stop_r.text
        finally:
            with contextlib.suppress(Exception):
                await pc.close()
            await client.delete(f"/v1/agents/{agent_name}?namespace={agents_ns}", headers=hdrs)
            await client.delete(f"/v1/api-keys/{pub_id}", headers=hdrs)


# ---------------------------------------------------------------------------
# High #3: Failure-Injection & Zero-Downtime Lifecycle E2E
# ---------------------------------------------------------------------------


async def verify_active_call_pdb_eviction_protection(
    *,
    gateway_url: str,
    agents_ns: str,
    runner_image: str,
    admin_password: str,
) -> None:
    """Verify pdb.activeAgents rejects Kubernetes Eviction (429) while a call is active."""
    pdb_check = await _kubectl_async(
        "-n", agents_ns, "get", "pdb", "voiceplane-active-calls-pdb", check=False
    )
    if pdb_check.returncode != 0:
        pytest.skip("pdb.activeAgents is not enabled in this cluster")

    agent_name = "e2e-pdb-bot"
    async with httpx.AsyncClient(base_url=gateway_url, timeout=30.0) as client:
        hdrs = await _admin_headers(client, admin_password)
        pub_id, pub_hdrs = await _create_public_key(client, hdrs, "e2e-pdb-pub", agents_ns)
        try:
            await _deploy_and_wait_warm(
                client,
                hdrs,
                agent_name=agent_name,
                agents_ns=agents_ns,
                runner_image=runner_image,
            )
            start_r = await client.post(
                f"/v1/public/{agent_name}/start?namespace={agents_ns}",
                json={"transport": "websocket"},
                headers=pub_hdrs,
            )
            assert start_r.status_code == 200, start_r.text
            started = start_r.json()
            pod_name = started["podName"]
            ws_url = _rewrite_ws_url(gateway_url, started["wsUrl"])

            async with websockets.connect(ws_url, open_timeout=15) as ws:
                ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                assert ready["event"] == "ready"

                # Wait briefly for the PDB controller to observe the pod's active label
                eviction_body = json.dumps(
                    {
                        "apiVersion": "policy/v1",
                        "kind": "Eviction",
                        "metadata": {"name": pod_name, "namespace": agents_ns},
                    }
                )
                blocked = False
                last_out = ""
                for _ in range(10):
                    ev = await _kubectl_async(
                        "create",
                        "--raw",
                        f"/api/v1/namespaces/{agents_ns}/pods/{pod_name}/eviction",
                        "-f",
                        "-",
                        stdin_text=eviction_body,
                        check=False,
                    )
                    last_out = f"rc={ev.returncode} stdout={ev.stdout} stderr={ev.stderr}"
                    if ev.returncode != 0 and (
                        "TooManyRequests" in ev.stderr
                        or "disruption budget" in ev.stderr.lower()
                        or "429" in ev.stderr
                    ):
                        blocked = True
                        break
                    await asyncio.sleep(0.5)

                assert blocked, f"Expected PDB 429 rejection on active pod {pod_name}: {last_out}"

                # Confirm the live call kept flowing uninterrupted after the rejected eviction
                await ws.send("still-alive-after-eviction")
                echoed = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                assert echoed["echo"] == "still-alive-after-eviction"
        finally:
            await client.delete(f"/v1/agents/{agent_name}?namespace={agents_ns}", headers=hdrs)
            await client.delete(f"/v1/api-keys/{pub_id}", headers=hdrs)


async def verify_abrupt_pod_crash_recovery(
    *,
    gateway_url: str,
    agents_ns: str,
    runner_image: str,
    admin_password: str,
    sink_url: str | None = None,
    test_deps_ns: str = "voiceplane-test-deps",
) -> None:
    """Force-kill active runner pod -> reaper ends session, fires webhook, operator refills pool."""
    agent_name = "e2e-crash-bot"
    async with httpx.AsyncClient(base_url=gateway_url, timeout=30.0) as client:
        hdrs = await _admin_headers(client, admin_password)
        pub_id, pub_hdrs = await _create_public_key(client, hdrs, "e2e-crash-pub", agents_ns)
        wh_id: str | None = None
        try:
            if sink_url:
                await client.delete(f"{sink_url}/events")
                wh_r = await client.post(
                    "/v1/webhooks",
                    json={
                        "name": "e2e-crash-wh",
                        "url": f"http://webhook-sink.{test_deps_ns}.svc.cluster.local:8080/events",
                        "events": ["session.completed", "session.error"],
                        "namespace": agents_ns,
                    },
                    headers=hdrs,
                )
                assert wh_r.status_code == 200, wh_r.text
                wh_id = wh_r.json()["id"]

            await _deploy_and_wait_warm(
                client,
                hdrs,
                agent_name=agent_name,
                agents_ns=agents_ns,
                runner_image=runner_image,
                min_agents=1,
            )

            start_r = await client.post(
                f"/v1/public/{agent_name}/start?namespace={agents_ns}",
                json={"transport": "websocket"},
                headers=pub_hdrs,
            )
            assert start_r.status_code == 200, start_r.text
            started = start_r.json()
            sid = started["sessionId"]
            crashed_pod = started["podName"]
            ws_url = _rewrite_ws_url(gateway_url, started["wsUrl"])

            async with websockets.connect(ws_url, open_timeout=15) as ws:
                ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                assert ready["event"] == "ready"

                # Simulate sudden OOMKill / node power-off
                await _kubectl_async(
                    "-n",
                    agents_ns,
                    "delete",
                    "pod",
                    crashed_pod,
                    "--force",
                    "--grace-period=0",
                )
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(ws.wait_closed(), timeout=20)

            # Gateway reaper marks the session terminal
            term = await _wait_session_terminal(client, hdrs, sid, timeout=60.0)
            assert term["status"] in ("completed", "error", "cancelled")

            # Durable webhook fires for the crashed session
            if sink_url and wh_id:
                loop = asyncio.get_running_loop()
                wh_deadline = loop.time() + 30.0
                matched = False
                while loop.time() < wh_deadline:
                    evts = (await client.get(f"{sink_url}/events")).json()
                    for ev in evts:
                        raw_body = ev.get("body")
                        body = (
                            raw_body if isinstance(raw_body, dict) else json.loads(raw_body or "{}")
                        )
                        if body.get("data", {}).get("sessionId") == sid and body.get("event") in (
                            "session.completed",
                            "session.error",
                        ):
                            matched = True
                            break
                    if matched:
                        break
                    await asyncio.sleep(1.0)
                assert matched, f"No completion/error webhook received for crashed session {sid}"

            # Operator automatically replenishes a brand-new warm pod (different name)
            loop = asyncio.get_running_loop()
            refill_deadline = loop.time() + 120.0
            replenished: list[str] = []
            while loop.time() < refill_deadline:
                res = await _kubectl_async(
                    "-n",
                    agents_ns,
                    "get",
                    "pods",
                    "-l",
                    f"voiceplane.io/agent={agent_name},voiceplane.io/state=warm",
                    "-o",
                    "jsonpath={.items[*].metadata.name}",
                    check=False,
                )
                warm = [p for p in res.stdout.split() if p.strip() and p != crashed_pod]
                if warm:
                    replenished = warm
                    break
                await asyncio.sleep(2.0)
            assert replenished, f"Operator did not replenish warm pod after {crashed_pod} crash"
        finally:
            if wh_id:
                await client.delete(f"/v1/webhooks/{wh_id}", headers=hdrs)
            await client.delete(f"/v1/agents/{agent_name}?namespace={agents_ns}", headers=hdrs)
            await client.delete(f"/v1/api-keys/{pub_id}", headers=hdrs)


async def verify_cooldown_pod_reuse(
    *,
    gateway_url: str,
    agents_ns: str,
    runner_image: str,
    admin_password: str,
) -> None:
    """reusePolicy: Cooldown returns the same pod to warm and serves a second session cleanly."""
    agent_name = "e2e-cooldown-bot"
    async with httpx.AsyncClient(base_url=gateway_url, timeout=30.0) as client:
        hdrs = await _admin_headers(client, admin_password)
        pub_id, pub_hdrs = await _create_public_key(client, hdrs, "e2e-cooldown-pub", agents_ns)
        try:
            await _deploy_and_wait_warm(
                client,
                hdrs,
                agent_name=agent_name,
                agents_ns=agents_ns,
                runner_image=runner_image,
                min_agents=1,
                spec_overrides={
                    "scaling": {
                        "minAgents": 1,
                        "maxAgents": 2,
                        "reusePolicy": "Cooldown",
                        "cooldownSeconds": 180,
                    },
                    "transports": {"default": "websocket", "websocket": {"enabled": True}},
                },
            )

            # Session #1
            s1_r = await client.post(
                f"/v1/public/{agent_name}/start?namespace={agents_ns}",
                json={"transport": "websocket"},
                headers=pub_hdrs,
            )
            assert s1_r.status_code == 200, s1_r.text
            s1 = s1_r.json()
            pod1 = s1["podName"]
            async with websockets.connect(
                _rewrite_ws_url(gateway_url, s1["wsUrl"]), open_timeout=15
            ) as ws1:
                ready1 = json.loads(await asyncio.wait_for(ws1.recv(), timeout=15))
                assert ready1["sessionId"] == s1["sessionId"]
                assert ready1["callCount"] == 1

            await _wait_session_terminal(client, hdrs, s1["sessionId"])

            # Wait for pod1 to transition back to warm
            loop = asyncio.get_running_loop()
            warm_deadline = loop.time() + 45.0
            returned_warm = False
            while loop.time() < warm_deadline:
                st = (
                    await _kubectl_async(
                        "-n",
                        agents_ns,
                        "get",
                        "pod",
                        pod1,
                        "-o",
                        "jsonpath={.metadata.labels['voiceplane\\.io/state']}",
                        check=False,
                    )
                ).stdout.strip()
                if st == "warm":
                    returned_warm = True
                    break
                await asyncio.sleep(1.0)
            assert returned_warm, f"Cooldown pod {pod1} did not return to warm state"

            # Session #2 must reuse pod1 with fresh sessionId
            s2_r = await client.post(
                f"/v1/public/{agent_name}/start?namespace={agents_ns}",
                json={"transport": "websocket"},
                headers=pub_hdrs,
            )
            assert s2_r.status_code == 200, s2_r.text
            s2 = s2_r.json()
            assert s2["podName"] == pod1, f"Expected reuse of {pod1}, got {s2['podName']}"
            assert s2["sessionId"] != s1["sessionId"]

            async with websockets.connect(
                _rewrite_ws_url(gateway_url, s2["wsUrl"]), open_timeout=15
            ) as ws2:
                ready2 = json.loads(await asyncio.wait_for(ws2.recv(), timeout=15))
                assert ready2["sessionId"] == s2["sessionId"]
                assert ready2["callCount"] == 2
        finally:
            await client.delete(f"/v1/agents/{agent_name}?namespace={agents_ns}", headers=hdrs)
            await client.delete(f"/v1/api-keys/{pub_id}", headers=hdrs)


async def verify_operator_leader_failover(
    *,
    gateway_url: str,
    agents_ns: str,
    release_ns: str,
    runner_image: str,
    admin_password: str,
) -> None:
    """Kill the active Operator Lease holder -> standby acquires Lease and reconciles an agent."""
    op_pods_res = await _kubectl_async(
        "-n",
        release_ns,
        "get",
        "pods",
        "-l",
        "app.kubernetes.io/component=operator",
        "-o",
        "jsonpath={.items[*].metadata.name}",
        check=False,
    )
    op_pods = [p for p in op_pods_res.stdout.split() if p.strip()]
    lease_res = await _kubectl_async(
        "-n",
        release_ns,
        "get",
        "lease",
        "voiceplane-operator-leader",
        "-o",
        "jsonpath={.spec.holderIdentity}",
        check=False,
    )
    if len(op_pods) < 2 or lease_res.returncode != 0 or not lease_res.stdout.strip():
        pytest.skip("Operator HA leader election (replicas >= 2) not enabled in this cluster")

    old_holder = lease_res.stdout.strip()
    leader_pod = next((p for p in op_pods if p in old_holder), op_pods[0])

    await _kubectl_async("-n", release_ns, "delete", "pod", leader_pod)

    # Wait for standby replica to acquire the Lease
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 90.0
    new_holder = old_holder
    while loop.time() < deadline:
        cur = (
            await _kubectl_async(
                "-n",
                release_ns,
                "get",
                "lease",
                "voiceplane-operator-leader",
                "-o",
                "jsonpath={.spec.holderIdentity}",
                check=False,
            )
        ).stdout.strip()
        if cur and cur != old_holder:
            new_holder = cur
            break
        await asyncio.sleep(2.0)
    assert new_holder != old_holder, f"Operator Lease holder never failed over from {old_holder}"

    # Verify the newly elected leader actively reconciles a fresh agent to warm
    agent_name = "e2e-failover-bot"
    async with httpx.AsyncClient(base_url=gateway_url, timeout=30.0) as client:
        hdrs = await _admin_headers(client, admin_password)
        try:
            warm = await _deploy_and_wait_warm(
                client,
                hdrs,
                agent_name=agent_name,
                agents_ns=agents_ns,
                runner_image=runner_image,
                min_agents=1,
            )
            assert len(warm) >= 1
        finally:
            await client.delete(f"/v1/agents/{agent_name}?namespace={agents_ns}", headers=hdrs)


async def verify_gateway_rolling_update_preserves_live_ws(
    *,
    gateway_url: str,
    agents_ns: str,
    release_ns: str,
    runner_image: str,
    admin_password: str,
) -> None:
    """Roll out Gateway deployment while a live proxied WebSocket call exchanges frames."""
    gw_pods = (
        await _kubectl_async(
            "-n",
            release_ns,
            "get",
            "pods",
            "-l",
            "app.kubernetes.io/component=gateway",
            "-o",
            "jsonpath={.items[*].metadata.name}",
        )
    ).stdout.split()
    if len(gw_pods) < 2:
        pytest.skip("Gateway rolling-update drain test requires >= 2 gateway replicas")

    agent_name = "e2e-gw-drain-bot"
    async with httpx.AsyncClient(base_url=gateway_url, timeout=30.0) as client:
        hdrs = await _admin_headers(client, admin_password)
        pub_id, pub_hdrs = await _create_public_key(client, hdrs, "e2e-drain-pub", agents_ns)
        try:
            await _deploy_and_wait_warm(
                client,
                hdrs,
                agent_name=agent_name,
                agents_ns=agents_ns,
                runner_image=runner_image,
                min_agents=1,
            )
            start_r = await client.post(
                f"/v1/public/{agent_name}/start?namespace={agents_ns}",
                json={"transport": "websocket"},
                headers=pub_hdrs,
            )
            assert start_r.status_code == 200, start_r.text
            started = start_r.json()
            ws_url = _rewrite_ws_url(gateway_url, started["wsUrl"])

            async with websockets.connect(ws_url, open_timeout=15) as ws:
                ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
                assert ready["event"] == "ready"

                # Trigger rolling restart of the multi-replica Gateway deployment
                await _kubectl_async(
                    "-n", release_ns, "rollout", "restart", "deploy/voiceplane-gateway"
                )

                # Wait until at least one brand-new Gateway pod is Ready while keeping WS alive
                old_set = set(gw_pods)
                loop = asyncio.get_running_loop()
                deadline = loop.time() + 120.0
                echo_count = 0
                new_pod_ready = False
                while loop.time() < deadline:
                    seq = echo_count + 1
                    await ws.send(f"rollout-ping-{seq}")
                    reply = json.loads(await asyncio.wait_for(ws.recv(), timeout=10))
                    assert reply["echo"] == f"rollout-ping-{seq}"
                    echo_count += 1

                    # Check whether a replacement Gateway pod is already Ready
                    jp = (
                        "jsonpath={range .items[*]}{.metadata.name}:"
                        "{.status.conditions[?(@.type=='Ready')].status}{'\\n'}{end}"
                    )
                    lines = (
                        await _kubectl_async(
                            "-n",
                            release_ns,
                            "get",
                            "pods",
                            "-l",
                            "app.kubernetes.io/component=gateway",
                            "-o",
                            jp,
                            check=False,
                        )
                    ).stdout.splitlines()
                    ready_new = [
                        line.split(":")[0]
                        for line in lines
                        if line.endswith(":True") and line.split(":")[0] not in old_set
                    ]
                    if ready_new and echo_count >= 5:
                        new_pod_ready = True
                        break
                    await asyncio.sleep(1.0)

                assert new_pod_ready, "Replacement Gateway pod never became Ready during live call"
                assert echo_count >= 5

            # Once the live WS closes cleanly, the draining Gateway pod exits and rollout finishes
            await _kubectl_async(
                "-n",
                release_ns,
                "rollout",
                "status",
                "deploy/voiceplane-gateway",
                "--timeout=180s",
            )
            health = await client.get("/healthz")
            assert health.status_code == 200
        finally:
            await client.delete(f"/v1/agents/{agent_name}?namespace={agents_ns}", headers=hdrs)
            await client.delete(f"/v1/api-keys/{pub_id}", headers=hdrs)
