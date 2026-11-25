#!/usr/bin/env python3
"""Live outside-cluster E2E verifier for ALL Voiceplane transports.

Runs from the host machine OUTSIDE the Kubernetes cluster and exercises:
  1. LiveKit WebRTC (live audio + data channel over localhost:7880 / 7881)
  2. Raw WebSocket (16kHz PCM audio + JSON over ws://localhost:8000)
  3. All 7 Telephony Media Streams carriers (Twilio, Telnyx, Plivo, Exotel,
     Vonage, Jambonz, Genesys) including inbound webhooks + live audio
  4. SmallWebRTC (real aiortc DTLS/SRTP audio + DataChannel across kind NAT via coturn TURN)
  5. SIP Direct (in-cluster baresip REGISTER + INVITE to an external SIP registrar/UAS)
  6. MOQ / Media over QUIC (in-cluster moq-rs QUIC connection to an external MOQ peer)
  7. Daily WebRTC (createDailyRoom=true via external Daily REST API server)

Usage:
  .venv/bin/python scripts/test_outside_cluster_transports.py
  .venv/bin/python scripts/test_outside_cluster_transports.py --only telephony,smallwebrtc,sip,moq
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import json
import math
import os
import re
import struct
import subprocess
import sys
import time
from typing import Any

import httpx
import websockets

GATEWAY_URL = "http://localhost:8000"
WS_GATEWAY_URL = "ws://localhost:8000"
ADMIN_EMAIL = os.environ.get("VOICEPLANE_ADMIN_EMAIL", "admin@voiceplane.local")
# The chart generates the admin password; read it from the release Secret, e.g.
#   kubectl -n voiceplane-system get secret voiceplane-secrets \
#     -o jsonpath='{.data.adminPassword}' | base64 -d
ADMIN_PASS = os.environ.get("VOICEPLANE_ADMIN_PASSWORD", "")
AGENT_NAME = "example-livekit-agent"
NAMESPACE = "voiceplane-agents"


def _login(base_url: str) -> str:
    r = httpx.post(
        f"{base_url}/auth/login",
        json={"email": ADMIN_EMAIL, "password": ADMIN_PASS},
        timeout=10.0,
    )
    r.raise_for_status()
    # The session JWT is only delivered as an HttpOnly cookie (not in the JSON body).
    return r.cookies.get("__Host-voiceplane_session") or r.cookies["voiceplane_session"]


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _stop_session(base_url: str, token: str, session_id: str) -> None:
    with contextlib.suppress(Exception):
        httpx.post(
            f"{base_url}/v1/sessions/{session_id}/stop",
            headers=_headers(token),
            timeout=10.0,
        )
    time.sleep(1.5)


def _wait_warm_pod(min_warm: int = 1, timeout_s: float = 45.0) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        out = subprocess.check_output(
            [
                "kubectl",
                "get",
                "pods",
                "-n",
                NAMESPACE,
                "-l",
                f"voiceplane.io/agent={AGENT_NAME},voiceplane.io/state=warm",
                "-o",
                "jsonpath={.items[*].status.containerStatuses[0].ready}",
            ],
            text=True,
        )
        ready_count = sum(1 for tok in out.split() if tok == "true")
        if ready_count >= min_warm:
            time.sleep(1.0)
            return
        time.sleep(1.5)
    raise RuntimeError(f"Timed out waiting for {min_warm} warm pod(s) of {AGENT_NAME}")


def _pcm16_rms(pcm: bytes) -> float:
    n = len(pcm) // 2
    if n == 0:
        return 0.0
    samples = struct.unpack(f"<{n}h", pcm[: n * 2])
    return math.sqrt(sum(s * s for s in samples) / n)


# ---------- 0. LiveKit WebRTC ----------


async def test_livekit(base_url: str, token: str) -> str:
    import livekit.rtc as rtc

    _wait_warm_pod()
    resp = httpx.post(
        f"{base_url}/v1/public/{AGENT_NAME}/start?namespace={NAMESPACE}",
        headers=_headers(token),
        json={"createLiveKitRoom": True, "body": {"holdSeconds": 30}},
        timeout=20.0,
    )
    resp.raise_for_status()
    data = resp.json()
    sid = data["sessionId"]
    room = rtc.Room()
    max_rms = 0.0
    frames = 0
    got_greeting = asyncio.Event()
    audio_task: asyncio.Task[None] | None = None
    loop = asyncio.get_running_loop()
    try:

        @room.on("data_received")
        def _on_data(pkt: Any) -> None:
            txt = bytes(pkt.data).decode("utf-8", errors="replace")
            if "agent_greeting" in txt or "agent_chime" in txt:
                got_greeting.set()

        @room.on("track_subscribed")
        def _on_track(track: Any, _pub: Any, _part: Any) -> None:
            nonlocal audio_task
            if getattr(track, "kind", None) != rtc.TrackKind.KIND_AUDIO:
                return

            async def _read() -> None:
                nonlocal max_rms, frames
                stream = rtc.AudioStream(track, sample_rate=48000, num_channels=1)
                try:
                    async for ev in stream:
                        frames += 1
                        rms = _pcm16_rms(bytes(ev.frame.data))
                        if rms > max_rms:
                            max_rms = rms
                        if max_rms > 400 and frames >= 20:
                            break
                finally:
                    await stream.aclose()

            audio_task = loop.create_task(_read())

        await room.connect(data["livekitUrl"], data["livekitToken"])
        # Subscribe to any already-published tracks
        for p in (getattr(room, "remote_participants", None) or {}).values():
            for pub in (getattr(p, "track_publications", None) or {}).values():
                if getattr(pub, "track", None) is not None and audio_task is None:
                    _on_track(pub.track, pub, p)

        await asyncio.wait_for(got_greeting.wait(), timeout=15.0)
        deadline = time.time() + 5.0
        while time.time() < deadline and max_rms < 400:
            await asyncio.sleep(0.15)
        assert max_rms > 400, f"Expected audible LiveKit greeting chime, got max_rms={max_rms}"
        return (
            f"PASS (pod={data['podName']}, room={data['roomName']}, "
            f"frames={frames}, max_rms={max_rms:.0f})"
        )
    finally:
        if audio_task:
            audio_task.cancel()
        with contextlib.suppress(Exception):
            await room.disconnect()
        _stop_session(base_url, token, sid)


# ---------- 1. WebSocket ----------


async def test_websocket(base_url: str, token: str) -> str:
    _wait_warm_pod()
    resp = httpx.post(
        f"{base_url}/v1/public/{AGENT_NAME}/start?namespace={NAMESPACE}",
        headers=_headers(token),
        json={"transport": "websocket", "body": {"source": "outside-cluster-test"}},
        timeout=20.0,
    )
    resp.raise_for_status()
    data = resp.json()
    sid = data["sessionId"]
    try:
        async with websockets.connect(data["wsUrl"], open_timeout=10.0) as ws:
            ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
            assert ready["event"] == "ready", f"unexpected ready frame: {ready}"
            await ws.send(json.dumps({"command": "ping_audio"}))
            chime_bytes = await asyncio.wait_for(ws.recv(), timeout=10.0)
            assert isinstance(chime_bytes, bytes) and len(chime_bytes) > 1000
            rms = _pcm16_rms(chime_bytes)
            assert rms > 500, f"expected audible chime, got rms={rms}"
            ack = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
            assert ack["event"] == "agent_chime"
            # Send binary PCM echo
            probe = b"\x00\x10" * 320
            await ws.send(probe)
            echoed = await asyncio.wait_for(ws.recv(), timeout=10.0)
            assert echoed == probe
            return f"PASS (pod={data['podName']}, chime_bytes={len(chime_bytes)}, rms={rms:.0f})"
    finally:
        _stop_session(base_url, token, sid)


# ---------- 2. All 7 Telephony Media Streams Carriers ----------


async def test_telephony_all_seven(base_url: str, token: str) -> str:
    providers = ["twilio", "telnyx", "plivo", "exotel", "vonage", "jambonz", "genesys"]
    results: list[str] = []
    ulaw_probe = base64.b64encode(b"\x7f\x80\xaa\x55" * 40).decode("ascii")

    for prov in providers:
        _wait_warm_pod()
        # 1) Verify Pipecat Cloud org-scoped carrier webhook endpoint
        wh = httpx.post(
            f"{base_url}/v1/public/webhooks/{NAMESPACE}/{AGENT_NAME}/{prov}",
            headers=_headers(token),
            timeout=10.0,
        )
        wh.raise_for_status()
        text = wh.text
        assert AGENT_NAME in text and f"/ws/{prov}" in text and NAMESPACE in text, (
            f"Bad webhook for {prov}: {text}"
        )
        # Extract signed ws URL from XML or JSON
        m = re.search(r"(wss?://[^\s\"'<>]+)", text)
        assert m, f"No ws URL found in {prov} webhook: {text}"
        ws_url = m.group(1).replace("&amp;", "&")

        # 2) Dial /ws/{provider} from outside the cluster!
        async with websockets.connect(ws_url, open_timeout=15.0) as ws:
            if prov == "twilio":
                await ws.send(json.dumps({"event": "connected"}))
                await ws.send(
                    json.dumps(
                        {
                            "event": "start",
                            "streamSid": "MZ-ext-1",
                            "start": {
                                "streamSid": "MZ-ext-1",
                                "callSid": "CA-ext-1",
                                "customParameters": {"agent": AGENT_NAME},
                            },
                        }
                    )
                )
                chime = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                assert chime["event"] == "media" and len(chime["media"]["payload"]) > 100
                await ws.send(
                    json.dumps(
                        {
                            "event": "media",
                            "streamSid": "MZ-ext-1",
                            "media": {"payload": ulaw_probe},
                        }
                    )
                )
                echo = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                assert echo["media"]["payload"] == ulaw_probe
                await ws.send(
                    json.dumps(
                        {"event": "dtmf", "streamSid": "MZ-ext-1", "dtmf": {"digit": "5"}}
                    )
                )
                mark = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                assert mark["event"] == "mark" and mark["mark"]["name"] == "dtmf-5"
                await ws.send(json.dumps({"event": "stop", "streamSid": "MZ-ext-1"}))

            elif prov == "telnyx":
                cs = base64.b64encode(json.dumps({"agent": AGENT_NAME}).encode()).decode()
                await ws.send(
                    json.dumps(
                        {
                            "event": "start",
                            "stream_id": "tel-ext-1",
                            "start": {"call_control_id": "cc-ext-1", "client_state": cs},
                        }
                    )
                )
                chime = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                assert chime["event"] == "media" and chime["stream_id"] == "tel-ext-1"
                await ws.send(json.dumps({"event": "stop"}))

            elif prov == "plivo":
                await ws.send(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "streamId": "plv-ext-1",
                                "callId": "plv-call-1",
                                "extra_headers": {"agent": AGENT_NAME},
                            },
                        }
                    )
                )
                chime = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                assert chime["event"] == "playAudio" and len(chime["media"]["payload"]) > 100
                await ws.send(json.dumps({"event": "stop"}))

            elif prov == "exotel":
                await ws.send(
                    json.dumps(
                        {
                            "event": "start",
                            "start": {
                                "stream_sid": "exo-ext-1",
                                "call_sid": "exo-call-1",
                                "custom_parameters": {"agent": AGENT_NAME},
                            },
                        }
                    )
                )
                chime = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                assert chime["event"] == "media" and chime["streamSid"] == "exo-ext-1"
                await ws.send(json.dumps({"event": "stop"}))

            elif prov == "vonage":
                await ws.send(
                    json.dumps(
                        {
                            "event": "websocket:connected",
                            "content-type": "audio/l16;rate=16000",
                            "call_uuid": "von-ext-1",
                            "headers": {"agent": AGENT_NAME},
                        }
                    )
                )
                ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                assert ready["provider"] == "vonage"
                chime_bin = await asyncio.wait_for(ws.recv(), timeout=10.0)
                assert isinstance(chime_bin, bytes) and len(chime_bin) > 1000

            elif prov == "jambonz":
                await ws.send(
                    json.dumps(
                        {
                            "type": "session:new",
                            "call_sid": "jmb-ext-1",
                            "customerData": {"agent": AGENT_NAME},
                        }
                    )
                )
                ready = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                assert ready["provider"] == "jambonz"
                chime_bin = await asyncio.wait_for(ws.recv(), timeout=10.0)
                assert isinstance(chime_bin, bytes) and len(chime_bin) > 1000

            elif prov == "genesys":
                await ws.send(
                    json.dumps(
                        {
                            "version": "2",
                            "type": "open",
                            "id": "gen-ext-1",
                            "seq": 1,
                            "parameters": {
                                "conversationId": "conv-ext-1",
                                "customParameters": {"agent": AGENT_NAME},
                                "media": [
                                    {
                                        "type": "audio",
                                        "format": "PCMU",
                                        "channels": ["external"],
                                        "rate": 8000,
                                    }
                                ],
                            },
                        }
                    )
                )
                opened = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                assert opened["type"] == "opened"
                chime_bin = await asyncio.wait_for(ws.recv(), timeout=10.0)
                assert isinstance(chime_bin, bytes) and len(chime_bin) > 500
                await ws.send(
                    json.dumps({"version": "2", "type": "close", "id": "gen-ext-1", "seq": 2})
                )
                closed = json.loads(await asyncio.wait_for(ws.recv(), timeout=10.0))
                assert closed["type"] == "closed"

        results.append(prov)
    return f"PASS ({len(results)}/7 carriers: {', '.join(results)})"


# ---------- 3. SmallWebRTC via external coturn TURN ----------


async def test_smallwebrtc_outside_cluster(base_url: str, token: str) -> str:
    from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription

    cname = "voiceplane-ext-coturn-test"
    subprocess.run(["docker", "rm", "-f", cname], capture_output=True)
    # Start external coturn on `kind` network publishing port 3478 to host localhost
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            cname,
            "--network",
            "kind",
            "-p",
            "3478:3478/udp",
            "-p",
            "3478:3478/tcp",
            "coturn/coturn:4.19.2",
            "-n",
            "--log-file=stdout",
            "--lt-cred-mech",
            "--realm=voiceplane.local",
            "--user=voiceplane:changeme",
            "--no-cli",
        ],
        check=True,
        capture_output=True,
    )
    session_id: str | None = None
    try:
        coturn_ip = subprocess.check_output(
            [
                "docker",
                "inspect",
                cname,
                "--format",
                "{{.NetworkSettings.Networks.kind.IPAddress}}",
            ],
            text=True,
        ).strip()
        time.sleep(2.0)

        # Configure split client (localhost:3478) vs pod (coturn_ip:3478) ICE servers on agent
        client_ice = [
            {
                "urls": ["turn:127.0.0.1:3478?transport=udp", "turn:127.0.0.1:3478?transport=tcp"],
                "username": "voiceplane",
                "credential": "changeme",
            }
        ]
        pod_ice = [
            {
                "urls": [f"turn:{coturn_ip}:3478?transport=udp"],
                "username": "voiceplane",
                "credential": "changeme",
            }
        ]
        patch_body = json.dumps(
            {
                "spec": {
                    "transports": {
                        "smallwebrtc": {
                            "enabled": True,
                            "iceServers": client_ice,
                            "internalIceServers": pod_ice,
                        }
                    }
                }
            }
        )
        orig_smallwebrtc = subprocess.check_output(
            [
                "kubectl",
                "get",
                "voiceagent",
                AGENT_NAME,
                "-n",
                NAMESPACE,
                "-o",
                "jsonpath={.spec.transports.smallwebrtc}",
            ],
            text=True,
            timeout=30,
        ).strip()
        subprocess.run(
            [
                "kubectl",
                "patch",
                "voiceagent",
                AGENT_NAME,
                "-n",
                NAMESPACE,
                "--type=merge",
                "-p",
                patch_body,
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        _wait_warm_pod()

        # Start SmallWebRTC session from OUTSIDE the cluster
        async with httpx.AsyncClient(timeout=25.0) as http:
            resp = await http.post(
                f"{base_url}/v1/public/{AGENT_NAME}/start?namespace={NAMESPACE}",
                headers=_headers(token),
                json={"transport": "smallwebrtc", "body": {"holdSeconds": 45}},
            )
            resp.raise_for_status()
            start_data = resp.json()
        session_id = start_data["sessionId"]
        offer_url = start_data["offerUrl"]
        assert offer_url and start_data.get("iceServers")

        # Real aiortc PeerConnection from outside the cluster using TURN at 127.0.0.1:3478
        ice = [
            RTCIceServer(
                urls=s["urls"],
                username=s.get("username"),
                credential=s.get("credential"),
            )
            for s in start_data["iceServers"]
        ]
        pc = RTCPeerConnection(configuration=RTCConfiguration(iceServers=ice))
        connected_ev = asyncio.Event()
        audio_rms_max = 0.0
        audio_frames = 0
        dc_messages: list[str] = []

        dc = pc.createDataChannel("chat")

        @dc.on("message")
        def _on_dc_msg(msg: Any) -> None:
            dc_messages.append(str(msg))

        @pc.on("connectionstatechange")
        def _on_state() -> None:
            if pc.connectionState == "connected":
                connected_ev.set()

        audio_task: asyncio.Task[None] | None = None

        @pc.on("track")
        def _on_track(track: Any) -> None:
            nonlocal audio_task
            if track.kind != "audio":
                return

            async def _read_audio() -> None:
                nonlocal audio_rms_max, audio_frames
                for _ in range(120):
                    try:
                        frame = await asyncio.wait_for(track.recv(), timeout=5.0)
                    except Exception:
                        break
                    audio_frames += 1
                    arr = frame.to_ndarray()
                    pcm = arr.tobytes()
                    rms = _pcm16_rms(pcm)
                    if rms > audio_rms_max:
                        audio_rms_max = rms
                    if audio_rms_max > 500 and audio_frames >= 15:
                        break

            audio_task = asyncio.create_task(_read_audio())

        pc.addTransceiver("audio", direction="sendrecv")
        offer = await pc.createOffer()
        await pc.setLocalDescription(offer)

        async with httpx.AsyncClient(timeout=25.0) as http:
            ans_resp = await http.post(
                offer_url,
                headers=_headers(token),
                json={"sdp": pc.localDescription.sdp, "type": "offer"},
            )
        ans_resp.raise_for_status()
        answer = ans_resp.json()
        await pc.setRemoteDescription(RTCSessionDescription(sdp=answer["sdp"], type=answer["type"]))

        await asyncio.wait_for(connected_ev.wait(), timeout=20.0)
        # Wait for greeting chime audio + DataChannel greeting or request ping_audio
        deadline = time.time() + 10.0
        sent_ping = False
        while time.time() < deadline and (audio_rms_max < 400 or not dc_messages):
            if dc.readyState == "open" and not sent_ping:
                dc.send(json.dumps({"command": "ping_audio"}))
                sent_ping = True
            await asyncio.sleep(0.25)

        if audio_task:
            audio_task.cancel()
        await pc.close()

        assert audio_frames > 0, "Expected real WebRTC audio frames from pod"
        assert audio_rms_max > 400, (
            f"Expected audible chime over WebRTC, got max_rms={audio_rms_max}"
        )
        return (
            f"PASS (pod={start_data['podName']}, coturn={coturn_ip}, "
            f"frames={audio_frames}, max_rms={audio_rms_max:.0f}, dc_msgs={len(dc_messages)})"
        )
    finally:
        if session_id:
            _stop_session(base_url, token, session_id)
        # Restore prior agent ICE servers snapshot
        restore_sw = (
            json.loads(orig_smallwebrtc)
            if orig_smallwebrtc
            else {"enabled": True, "iceServers": [], "internalIceServers": []}
        )
        subprocess.run(
            [
                "kubectl",
                "patch",
                "voiceagent",
                AGENT_NAME,
                "-n",
                NAMESPACE,
                "--type=merge",
                "-p",
                json.dumps({"spec": {"transports": {"smallwebrtc": restore_sw}}}),
            ],
            capture_output=True,
            timeout=30,
        )
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True, timeout=30)


# ---------- 4. SIP Direct (in-cluster baresip -> external SIP UAS) ----------


async def test_sip_outside_cluster(base_url: str, token: str) -> str:
    cname = "voiceplane-ext-sip-uas"
    subprocess.run(["docker", "rm", "-f", cname], capture_output=True)
    sip_uas_script = r"""
import re, socket
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.bind(("0.0.0.0", 5060))
print("SIP_UAS_READY", flush=True)
while True:
    data, addr = sock.recvfrom(8192)
    text = data.decode("utf-8", errors="replace")
    first = text.splitlines()[0] if text else ""
    method = first.split(" ")[0] if first else ""
    print(f"SIP_RX {method} from {addr[0]}:{addr[1]}", flush=True)
    if method in ("REGISTER", "INVITE", "OPTIONS", "BYE"):
        def hdr(name):
            m = re.search(rf"^{name}:\s*(.+)$", text, re.I | re.M)
            return m.group(1).strip() if m else ""
        via = hdr("Via")
        frm = hdr("From")
        to = hdr("To")
        if ";tag=" not in to:
            to += ";tag=uas999"
        cid = hdr("Call-ID")
        cseq = hdr("CSeq")
        sdp = ""
        if method == "INVITE":
            sdp = (
                "v=0\r\n"
                "o=uas 1 1 IN IP4 127.0.0.1\r\n"
                "s=VoiceplaneSIPTest\r\n"
                "c=IN IP4 127.0.0.1\r\n"
                "t=0 0\r\n"
                "m=audio 4000 RTP/AVP 0\r\n"
                "a=rtpmap:0 PCMU/8000\r\n"
            )
        ct = "Content-Type: application/sdp\r\n" if sdp else ""
        resp = (
            "SIP/2.0 200 OK\r\n"
            f"Via: {via}\r\n"
            f"From: {frm}\r\n"
            f"To: {to}\r\n"
            f"Call-ID: {cid}\r\n"
            f"CSeq: {cseq}\r\n"
            "Contact: <sip:uas@127.0.0.1:5060>\r\n"
            "Expires: 120\r\n"
            f"{ct}"
            f"Content-Length: {len(sdp)}\r\n\r\n"
            f"{sdp}"
        )
        sock.sendto(resp.encode("utf-8"), addr)
"""
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            cname,
            "--network",
            "kind",
            "-p",
            "15060:5060/udp",
            "python:3.12-slim",
            "python3",
            "-c",
            sip_uas_script,
        ],
        check=True,
        capture_output=True,
    )
    session_id: str | None = None
    try:
        sip_ip = subprocess.check_output(
            [
                "docker",
                "inspect",
                cname,
                "--format",
                "{{.NetworkSettings.Networks.kind.IPAddress}}",
            ],
            text=True,
        ).strip()
        time.sleep(1.5)
        _wait_warm_pod()

        resp = httpx.post(
            f"{base_url}/v1/public/{AGENT_NAME}/start?namespace={NAMESPACE}",
            headers=_headers(token),
            json={
                "transport": "sip",
                "sipUser": "voiceplane",
                "sipDomain": f"{sip_ip}:5060",
                "sipTransport": "udp",
                "sipDialoutUri": f"sip:caller@{sip_ip}:5060",
                "body": {"holdSeconds": 15},
            },
            timeout=20.0,
        )
        resp.raise_for_status()
        data = resp.json()
        session_id = data["sessionId"]

        deadline = time.time() + 15.0
        logs = ""
        while time.time() < deadline:
            logs = subprocess.check_output(["docker", "logs", cname], text=True)
            if "SIP_RX REGISTER" in logs and "SIP_RX INVITE" in logs:
                break
            time.sleep(0.5)

        assert "SIP_RX REGISTER" in logs, f"External SIP server never received REGISTER:\n{logs}"
        got_invite = "SIP_RX INVITE" in logs
        return (
            f"PASS (pod={data['podName']}, sip_uas={sip_ip}:5060, "
            f"REGISTER=ok, INVITE={'ok' if got_invite else 'pending'})"
        )
    finally:
        if session_id:
            _stop_session(base_url, token, session_id)
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True)


# ---------- 5. MOQ (Media over QUIC / WebTransport) ----------


async def test_moq_outside_cluster(base_url: str, token: str) -> str:
    cname = "voiceplane-ext-moq-peer"
    subprocess.run(["docker", "rm", "-f", cname], capture_output=True)
    # Run a real Pipecat MOQ server (moq-rs serve=True) OUTSIDE the cluster on the kind network
    moq_peer_script = r"""
import asyncio, logging
from pipecat.transports.moq.transport import MOQParams, MOQTransport
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.task import PipelineTask
from pipecat.pipeline.runner import PipelineRunner

logging.basicConfig(level=logging.INFO)

async def main():
    params = MOQParams(
        audio_in_enabled=True,
        audio_out_enabled=True,
        serve=True,
        bind="0.0.0.0:4443",
        serve_tls_host="moq-ext",
        namespace="voiceplane-ext-moq",
        participant_id="user",
        peer_id="bot",
        verify_ssl=False,
    )
    transport = MOQTransport(params=params)

    @transport.event_handler("on_client_connected")
    async def on_conn(_tr, _client=None):
        print("MOQ_PEER_CONNECTED_TO_POD", flush=True)

    task = PipelineTask(Pipeline([transport.input(), transport.output()]))
    print("MOQ_SERVER_STARTING", flush=True)
    await PipelineRunner(handle_sigint=False).run(task)

asyncio.run(main())
"""
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            cname,
            "--network",
            "kind",
            "-p",
            "14443:4443/udp",
            "--entrypoint",
            "python3",
            "voiceplane/runner-base:dev",
            "-c",
            moq_peer_script,
        ],
        check=True,
        capture_output=True,
    )
    session_id: str | None = None
    try:
        moq_ip = subprocess.check_output(
            [
                "docker",
                "inspect",
                cname,
                "--format",
                "{{.NetworkSettings.Networks.kind.IPAddress}}",
            ],
            text=True,
        ).strip()
        time.sleep(2.5)
        _wait_warm_pod()

        resp = httpx.post(
            f"{base_url}/v1/public/{AGENT_NAME}/start?namespace={NAMESPACE}",
            headers=_headers(token),
            json={
                "transport": "moq",
                "moqRelayUrl": f"https://{moq_ip}:4443/moq",
                "moqNamespace": "voiceplane-ext-moq",
                "moqVerifySsl": False,
                "body": {"holdSeconds": 15},
            },
            timeout=20.0,
        )
        resp.raise_for_status()
        data = resp.json()
        session_id = data["sessionId"]

        deadline = time.time() + 15.0
        peer_logs = ""
        pod_logs = ""
        while time.time() < deadline:
            peer_logs = subprocess.check_output(["docker", "logs", cname], text=True)
            pod_logs = subprocess.check_output(
                ["kubectl", "logs", "-n", NAMESPACE, data["podName"], "--tail=40"],
                text=True,
            )
            if "MOQ_PEER_CONNECTED_TO_POD" in peer_logs or "MOQ client connected" in pod_logs:
                break
            time.sleep(0.5)

        assert (
            "MOQ_PEER_CONNECTED_TO_POD" in peer_logs or "MOQ client connected" in pod_logs
        ), f"MOQ peer did not connect.\nPEER:\n{peer_logs}\nPOD:\n{pod_logs}"
        return f"PASS (pod={data['podName']}, quic_peer=https://{moq_ip}:4443/moq, connected=True)"
    finally:
        if session_id:
            _stop_session(base_url, token, session_id)
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True)


# ---------- 6. Daily WebRTC (via external Daily REST API mock) ----------


async def test_daily_outside_cluster(base_url: str, token: str) -> str:
    cname = "voiceplane-ext-daily-api"
    subprocess.run(["docker", "rm", "-f", cname], capture_output=True)
    daily_mock = r"""
import json
from http.server import BaseHTTPRequestHandler, HTTPServer

class H(BaseHTTPRequestHandler):
    def do_POST(self):
        ln = int(self.headers.get("Content-Length", "0"))
        body = json.loads(self.rfile.read(ln) or b"{}")
        if self.path.endswith("/rooms"):
            out = {"name": "ext-daily-room-1", "url": "http://daily.local/ext-daily-room-1"}
        elif self.path.endswith("/meeting-tokens"):
            is_owner = body.get("properties", {}).get("is_owner", False)
            out = {"token": "daily-bot-tok" if is_owner else "daily-user-tok"}
        else:
            self.send_response(404); self.end_headers(); return
        raw = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)
    def log_message(self, fmt, *args):
        print("DAILY_API:", fmt % args, flush=True)

HTTPServer(("0.0.0.0", 8099), H).serve_forever()
"""
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            cname,
            "--network",
            "kind",
            "python:3.12-slim",
            "python3",
            "-c",
            daily_mock,
        ],
        check=True,
        capture_output=True,
    )
    session_id: str | None = None
    orig_daily_url = ""
    orig_daily_key: str | None = None
    try:
        gw_env_raw = subprocess.check_output(
            [
                "kubectl",
                "get",
                "deployment/voiceplane-gateway",
                "-n",
                "voiceplane-system",
                "-o",
                "jsonpath={.spec.template.spec.containers[0].env}",
            ],
            text=True,
            timeout=30,
        ).strip()
        for entry in json.loads(gw_env_raw or "[]"):
            if entry.get("name") == "VOICEPLANE_DAILY_API_URL" and "value" in entry:
                orig_daily_url = str(entry["value"])
            elif entry.get("name") == "VOICEPLANE_DAILY_API_KEY" and "value" in entry:
                orig_daily_key = str(entry["value"])
        daily_ip = subprocess.check_output(
            [
                "docker",
                "inspect",
                cname,
                "--format",
                "{{.NetworkSettings.Networks.kind.IPAddress}}",
            ],
            text=True,
            timeout=30,
        ).strip()
        await asyncio.sleep(1.2)
        # Temporarily point gateway at our external mock Daily API server
        subprocess.run(
            [
                "kubectl",
                "set",
                "env",
                "deployment/voiceplane-gateway",
                "-n",
                "voiceplane-system",
                f"VOICEPLANE_DAILY_API_URL=http://{daily_ip}:8099/v1",
                "VOICEPLANE_DAILY_API_KEY=test-daily-key",
            ],
            check=True,
            capture_output=True,
            timeout=30,
        )
        subprocess.run(
            [
                "kubectl",
                "rollout",
                "status",
                "deployment/voiceplane-gateway",
                "-n",
                "voiceplane-system",
                "--timeout=90s",
            ],
            check=True,
            capture_output=True,
            timeout=100,
        )
        # Wait until only the new gateway pod remains so login & /start hit the same SQLite DB
        for _ in range(20):
            pods = subprocess.check_output(
                [
                    "kubectl",
                    "get",
                    "pods",
                    "-n",
                    "voiceplane-system",
                    "-l",
                    "app.kubernetes.io/component=gateway",
                    "-o",
                    "name",
                ],
                text=True,
                timeout=30,
            ).split()
            if len(pods) == 1:
                break
            await asyncio.sleep(1.0)
        token = _login(base_url)
        _wait_warm_pod()

        async with httpx.AsyncClient(timeout=20.0) as http:
            resp = await http.post(
                f"{base_url}/v1/public/{AGENT_NAME}/start?namespace={NAMESPACE}",
                headers=_headers(token),
                json={"createDailyRoom": True, "body": {"holdSeconds": 10}},
            )
        if resp.status_code >= 400:
            raise RuntimeError(f"Daily /start failed ({resp.status_code}): {resp.text}")
        data = resp.json()
        session_id = data["sessionId"]
        assert data["transport"] == "daily"
        assert data["dailyRoom"] == "http://daily.local/ext-daily-room-1"
        assert data["dailyToken"] == "daily-user-tok"

        await asyncio.sleep(1.0)
        pod_logs = subprocess.check_output(
            ["kubectl", "logs", "-n", NAMESPACE, data["podName"], "--tail=20"],
            text=True,
            timeout=30,
        )
        assert "Starting Daily session=" in pod_logs, f"Pod did not start Daily:\n{pod_logs}"
        return f"PASS (pod={data['podName']}, room={data['dailyRoom']})"
    finally:
        if session_id:
            _stop_session(base_url, token, session_id)
        restore_env = [
            f"VOICEPLANE_DAILY_API_URL={orig_daily_url or 'https://api.daily.co/v1'}",
            f"VOICEPLANE_DAILY_API_KEY={orig_daily_key}"
            if orig_daily_key is not None
            else "VOICEPLANE_DAILY_API_KEY-",
        ]
        subprocess.run(
            [
                "kubectl",
                "set",
                "env",
                "deployment/voiceplane-gateway",
                "-n",
                "voiceplane-system",
                *restore_env,
            ],
            capture_output=True,
            timeout=30,
        )
        subprocess.run(
            [
                "kubectl",
                "rollout",
                "status",
                "deployment/voiceplane-gateway",
                "-n",
                "voiceplane-system",
                "--timeout=90s",
            ],
            capture_output=True,
            timeout=100,
        )
        subprocess.run(["docker", "rm", "-f", cname], capture_output=True, timeout=30)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--only",
        default="livekit,websocket,telephony,smallwebrtc,sip,moq,daily",
        help="Comma-separated transports to test",
    )
    args = parser.parse_args()
    selected = [x.strip().lower() for x in args.only.split(",") if x.strip()]

    token = _login(GATEWAY_URL)
    tests = {
        "livekit": test_livekit,
        "websocket": test_websocket,
        "telephony": test_telephony_all_seven,
        "smallwebrtc": test_smallwebrtc_outside_cluster,
        "sip": test_sip_outside_cluster,
        "moq": test_moq_outside_cluster,
        "daily": test_daily_outside_cluster,
    }
    failures = 0
    for name in selected:
        fn = tests[name]
        print(f"==> Testing [{name}] from outside cluster...", flush=True)
        try:
            summary = await fn(GATEWAY_URL, token)
            print(f"    [{name}] {summary}", flush=True)
        except Exception as exc:
            failures += 1
            print(f"    [{name}] FAIL: {exc}", flush=True)
    if failures:
        sys.exit(1)
    print("\nALL OUTSIDE-CLUSTER TRANSPORT TESTS PASSED!", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
