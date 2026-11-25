"""Real-container Asterisk PBX + LiveKit SIP integration test (Digest Auth, RTP, DTMF, 3-leg REFER).

Runs real ``valkey/valkey:9.2-alpine``, ``livekit/livekit-server:v1.13.11``,
``livekit/sip:v1.25.0``, and ``andrius/asterisk:latest`` (PJSIP PBX) containers on an isolated
Docker bridge network with a real ``livekit.rtc.Room`` bot participant to verify:

1. **Inbound SIP Trunk with Digest Auth (407 challenge-response):** Asterisk originates a real
   SIP call into ``livekit/sip`` -> ``livekit/livekit-server`` fires a real HS256-JWT-signed
   webhook -> Voiceplane Gateway dispatches a warm pod -> ``livekit.rtc.Room`` joins and subscribes
   -> ``livekit/sip`` answers ``200 OK`` (SDP) -> Asterisk streams real 1004Hz ``Milliwatt()`` RTP
   PCMU/8000 audio -> bot verifies real decoded PCM audio RMS energy > 500.
2. **Outbound SIP Trunk with Digest Auth (401 challenge-response):** Voiceplane
   ``POST /v1/agents/ast-bot/dialout`` -> ``livekit/sip`` authenticates to Asterisk -> Asterisk
   answers and sends real RFC 4733 DTMF ``79`` -> bot receives real ``sip_dtmf_received`` events.
3. **Gateway -> Runner -> LiveKit -> Asterisk RFC 4733 DTMF:** Voiceplane
   ``POST /v1/sessions/{id}/dtmf`` (``"42"``) -> runner publishes real DTMF via
   ``room.local_participant.publish_dtmf()`` -> ``livekit/sip`` sends RFC 4733 RTP packets ->
   Asterisk ``Read()`` receives ``VOICEPLANE_ASTERISK_GOT_DTMF=42``.
4. **Full 3-leg cold transfer inside Asterisk:** Voiceplane ``POST /v1/sessions/{id}/transfer``
   (``sip:2000@asterisk``) -> ``livekit/sip`` sends SIP ``REFER`` -> Asterisk transfers the live
   channel to extension ``2000`` and logs ``VOICEPLANE_TRANSFER_TARGET_ANSWERED=2000``.

Opt-in via ``VOICEPLANE_DOCKER_TESTS=1`` (or ``make test-docker``).
"""

from __future__ import annotations

import asyncio
import math
import os
import shutil
import socket
import struct
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request
from livekit import rtc
from voiceplane_common.crd import VoiceAgentSpec

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(
        os.environ.get("VOICEPLANE_DOCKER_TESTS") != "1"
        or shutil.which("docker") is None
        or subprocess.run(
            ["docker", "info"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        ).returncode
        != 0,
        reason="Set VOICEPLANE_DOCKER_TESTS=1 with a running Docker daemon to run Docker tests",
    ),
]

_DTMF_CODES: dict[str, int] = {
    "0": 0,
    "1": 1,
    "2": 2,
    "3": 3,
    "4": 4,
    "5": 5,
    "6": 6,
    "7": 7,
    "8": 8,
    "9": 9,
    "*": 10,
    "#": 11,
}


def _free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _docker_rm(*names: str) -> None:
    for name in names:
        subprocess.run(
            ["docker", "rm", "-f", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )


def _docker_logs(name: str, tail: int = 120) -> str:
    res = subprocess.run(
        ["docker", "logs", "--tail", str(tail), name],
        capture_output=True,
        text=True,
        check=False,
    )
    return (res.stdout + "\n" + res.stderr).strip()


def _docker_exec(name: str, *cmd: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", "exec", name, *cmd],
        capture_output=True,
        text=True,
        check=False,
    )


async def _wait_http_ready(url: str, timeout_s: float = 45.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    async with httpx.AsyncClient(timeout=2.0) as client:
        while asyncio.get_running_loop().time() < deadline:
            try:
                resp = await client.get(url)
                if resp.status_code < 500:
                    return
            except Exception:
                pass
            await asyncio.sleep(0.25)
    raise TimeoutError(f"Timed out waiting for HTTP {url}")


async def _wait_asterisk_ready(container: str, timeout_s: float = 45.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        res = _docker_exec(container, "asterisk", "-rx", "pjsip show endpoints")
        if res.returncode == 0 and "livekit-trunk" in res.stdout:
            return
        await asyncio.sleep(0.5)
    raise TimeoutError(
        f"Asterisk PJSIP endpoint livekit-trunk not ready.\nLogs:\n{_docker_logs(container)}"
    )


def _pcm16_rms(pcm_bytes: bytes) -> float:
    n = len(pcm_bytes) // 2
    if n == 0:
        return 0.0
    samples = struct.unpack(f"<{n}h", pcm_bytes[: n * 2])
    return math.sqrt(sum(s * s for s in samples) / n)


class _RealLiveKitBotParticipant:
    """Real WebRTC ``livekit.rtc.Room`` participant bridging audio + RFC 4733 DTMF."""

    def __init__(self, url: str, token: str) -> None:
        self.url = url
        self.token = token
        self.room = rtc.Room()
        self.received_dtmf: list[str] = []
        self.max_rx_rms: float = 0.0
        self.rx_audio_frames: int = 0
        self._tasks: list[asyncio.Task[Any]] = []
        self._audio_source: rtc.AudioSource | None = None
        self._stop = asyncio.Event()

    async def connect(self) -> None:
        @self.room.on("sip_dtmf_received")
        def _on_dtmf(ev: Any) -> None:
            digit = str(getattr(ev, "digit", "") or "")
            if digit:
                self.received_dtmf.append(digit)

        @self.room.on("track_subscribed")
        def _on_track(
            track: rtc.Track, _pub: rtc.RemoteTrackPublication, _part: rtc.RemoteParticipant
        ) -> None:
            if track.kind == rtc.TrackKind.KIND_AUDIO:
                self._tasks.append(asyncio.create_task(self._read_audio(track)))

        await self.room.connect(self.url, self.token)

        # Publish a real 440Hz PCM audio track so bidirectional RTP flows immediately
        source = rtc.AudioSource(sample_rate=48000, num_channels=1)
        self._audio_source = source
        local_track = rtc.LocalAudioTrack.create_audio_track("bot-mic", source)
        await self.room.local_participant.publish_track(
            local_track,
            rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE),
        )
        self._tasks.append(asyncio.create_task(self._pump_tone(source)))

        # Attach to any audio tracks already published before our handler registered
        for part in self.room.remote_participants.values():
            for pub in part.track_publications.values():
                if pub.track is not None and pub.track.kind == rtc.TrackKind.KIND_AUDIO:
                    self._tasks.append(asyncio.create_task(self._read_audio(pub.track)))

    async def _pump_tone(self, source: rtc.AudioSource) -> None:
        sr = 48000
        frame_samples = 960  # 20ms @ 48kHz
        phase = 0.0
        step = 2.0 * math.pi * 440.0 / sr
        try:
            while not self._stop.is_set():
                buf = bytearray(frame_samples * 2)
                for i in range(frame_samples):
                    val = int(4000 * math.sin(phase))
                    struct.pack_into("<h", buf, i * 2, val)
                    phase += step
                frame = rtc.AudioFrame(
                    data=bytes(buf),
                    sample_rate=sr,
                    num_channels=1,
                    samples_per_channel=frame_samples,
                )
                await source.capture_frame(frame)
                await asyncio.sleep(0.018)
        except asyncio.CancelledError:
            pass

    async def _read_audio(self, track: rtc.Track) -> None:
        stream = rtc.AudioStream(track, sample_rate=48000, num_channels=1)
        try:
            async for event in stream:
                self.rx_audio_frames += 1
                rms = _pcm16_rms(bytes(event.frame.data))
                if rms > self.max_rx_rms:
                    self.max_rx_rms = rms
        except asyncio.CancelledError:
            pass
        finally:
            with suppress(Exception):
                await stream.aclose()

    async def send_dtmf(self, digits: str) -> None:
        for ch in digits:
            code = _DTMF_CODES.get(ch)
            if code is None:
                continue
            await self.room.local_participant.publish_dtmf(code=code, digit=ch)
            await asyncio.sleep(0.35)

    async def close(self) -> None:
        self._stop.set()
        for t in self._tasks:
            t.cancel()
        for t in self._tasks:
            with suppress(asyncio.CancelledError, Exception):
                await t
        with suppress(Exception):
            await self.room.disconnect()


async def test_docker_asterisk_pbx_auth_rtp_dtmf_and_transfer(
    gateway_app, k8s, register_warm_pod, live_server
) -> None:
    lk_http_port = _free_tcp_port()
    lk_rtc_tcp = _free_tcp_port()
    gw_port = _free_tcp_port()
    runner_port = _free_tcp_port()

    lk_key = "vp_ast_test_key"
    lk_secret = "vp_ast_test_secret_at_least_32_characters_long!!"
    gw_base = f"http://127.0.0.1:{gw_port}"

    net_name = f"vp-it-astnet-{lk_http_port}"
    c_valkey = f"vp-it-ast-valkey-{lk_http_port}"
    c_lk = f"vp-it-ast-lk-{lk_http_port}"
    c_sip = f"vp-it-ast-lksip-{lk_http_port}"
    c_ast = f"vp-it-asterisk-{lk_http_port}"
    _docker_rm(c_ast, c_sip, c_lk, c_valkey)
    subprocess.run(
        ["docker", "network", "rm", net_name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )

    tmpdir = Path(tempfile.mkdtemp(prefix="vp-ast-"))

    # LiveKit Server config: matching rtc.tcp_port + loopback candidate allows host livekit.rtc
    # AND in-Docker livekit/sip to establish real WebRTC media simultaneously.
    lk_cfg_path = tmpdir / "livekit.yaml"
    lk_cfg_path.write_text(
        f"""
port: 7880
bind_addresses:
  - "0.0.0.0"
rtc:
  tcp_port: {lk_rtc_tcp}
  port_range_start: 50000
  port_range_end: 50020
  use_external_ip: false
  enable_loopback_candidate: true
keys:
  {lk_key}: {lk_secret}
redis:
  address: "valkey:6379"
webhook:
  api_key: "{lk_key}"
  urls:
    - "http://host.docker.internal:{gw_port}/v1/public/webhooks/livekit"
logging:
  level: info
""",
        encoding="utf-8",
    )
    os.chmod(lk_cfg_path, 0o644)

    # Asterisk PJSIP PBX config with bidirectional Digest Auth + RFC 4733 DTMF + REFER transfer
    pjsip_conf = tmpdir / "pjsip.conf"
    pjsip_conf.write_text(
        """
[transport-udp]
type=transport
protocol=udp
bind=0.0.0.0:5060

[livekit-in-auth]
type=auth
auth_type=userpass
username=vp-out-user
password=vp-out-secret

[livekit-out-auth]
type=auth
auth_type=userpass
username=vp-in-user
password=vp-in-secret

[livekit-trunk]
type=endpoint
transport=transport-udp
context=from-livekit
disallow=all
allow=ulaw
dtmf_mode=rfc4733
direct_media=no
allow_transfer=yes
from_user=+15559990000
auth=livekit-in-auth
outbound_auth=livekit-out-auth
aors=livekit-trunk

[livekit-trunk]
type=aor
contact=sip:livekit-sip:5060

[livekit-trunk]
type=identify
endpoint=livekit-trunk
match=livekit-sip
""",
        encoding="utf-8",
    )

    extensions_conf = tmpdir / "extensions.conf"
    extensions_conf.write_text(
        """
[globals]

[from-livekit]
; Outbound call from Voiceplane -> LiveKit SIP -> Asterisk (401 Digest Auth).
; Bridged via Local/ so Asterisk chan_pjsip can execute a real 3-leg blind REFER transfer to 2000.
exten => +15559876543,1,NoOp(VOICEPLANE_OUTBOUND_ANSWERED)
 same => n,Dial(Local/outbound-app@from-livekit)
 same => n,Hangup()

exten => outbound-app,1,Answer()
 same => n,Wait(1.5)
 same => n,SendDTMF(79,250)
 same => n,Read(GOT_DTMF,,2,,,15)
 same => n,Verbose(0,VOICEPLANE_ASTERISK_GOT_DTMF=${GOT_DTMF})
 same => n,Milliwatt()
 same => n,Hangup()

; 3rd-leg transfer target invoked when LiveKit SIP sends REFER sip:2000@asterisk
exten => 2000,1,NoOp(VOICEPLANE_TRANSFER_TARGET_ANSWERED=2000)
 same => n,Verbose(0,VOICEPLANE_TRANSFER_TARGET_ANSWERED=2000)
 same => n,Answer()
 same => n,Milliwatt()
 same => n,Wait(2)
 same => n,Hangup()

[inbound-caller]
; Originated by Asterisk -> LiveKit SIP (407 Digest Auth) -> plays 1004Hz Milliwatt over real RTP
exten => s,1,Verbose(0,VOICEPLANE_INBOUND_CALL_CONNECTED=1)
 same => n,Milliwatt()
 same => n,Hangup()
""",
        encoding="utf-8",
    )

    rtp_conf = tmpdir / "rtp.conf"
    rtp_conf.write_text(
        """
[general]
rtpstart=10000
rtpend=10050
""",
        encoding="utf-8",
    )

    logger_conf = tmpdir / "logger.conf"
    logger_conf.write_text(
        """
[general]

[logfiles]
console => notice,warning,error,verbose
""",
        encoding="utf-8",
    )
    for f in (pjsip_conf, extensions_conf, rtp_conf, logger_conf):
        os.chmod(f, 0o644)

    sip_cfg_body = f"""
api_key: "{lk_key}"
api_secret: "{lk_secret}"
ws_url: "ws://livekit:7880"
redis:
  address: "valkey:6379"
sip_port: 5060
rtp_port: 10000-10050
use_external_ip: false
logging:
  level: info
"""

    # Runner server captures /activate payloads and forwards /dtmf into the main loop's LiveKit bot
    main_loop = asyncio.get_running_loop()
    activations: list[dict[str, Any]] = []
    bots_by_session: dict[str, _RealLiveKitBotParticipant] = {}
    runner_app = FastAPI()

    @runner_app.post("/activate")
    async def runner_activate(request: Request) -> dict[str, Any]:
        body = await request.json()
        activations.append(body)
        return {"activated": True, "sessionId": body.get("sessionId")}

    @runner_app.post("/dtmf")
    async def runner_dtmf(request: Request) -> dict[str, Any]:
        body = await request.json()
        digits = str(body.get("digits") or "")
        assert activations, "No active bot session for DTMF"
        sid = str(activations[-1]["sessionId"])
        bot = bots_by_session[sid]
        fut = asyncio.run_coroutine_threadsafe(bot.send_dtmf(digits), main_loop)
        await asyncio.wrap_future(fut)
        return {"sent": True, "digits": digits}

    @runner_app.post("/stop")
    async def runner_stop() -> dict[str, bool]:
        return {"stopped": True}

    live_server(runner_app, port=runner_port)

    try:
        subprocess.run(
            ["docker", "network", "create", net_name],
            check=True,
            stdout=subprocess.DEVNULL,
        )

        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                c_valkey,
                "--network",
                net_name,
                "--network-alias",
                "valkey",
                "valkey/valkey:9.2-alpine",
                "valkey-server",
                "--save",
                "",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )

        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                c_lk,
                "--network",
                net_name,
                "--network-alias",
                "livekit",
                "--add-host=host.docker.internal:host-gateway",
                "-p",
                f"127.0.0.1:{lk_http_port}:7880",
                "-p",
                f"127.0.0.1:{lk_rtc_tcp}:{lk_rtc_tcp}",
                "-v",
                f"{lk_cfg_path}:/etc/livekit/livekit.yaml:ro",
                "livekit/livekit-server:v1.13.11",
                "--config",
                "/etc/livekit/livekit.yaml",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        await _wait_http_ready(f"http://127.0.0.1:{lk_http_port}/", timeout_s=30.0)

        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                c_sip,
                "--network",
                net_name,
                "--network-alias",
                "livekit-sip",
                "-e",
                f"SIP_CONFIG_BODY={sip_cfg_body}",
                "livekit/sip:v1.25.0",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )

        subprocess.run(
            [
                "docker",
                "run",
                "-d",
                "--name",
                c_ast,
                "--network",
                net_name,
                "--network-alias",
                "asterisk",
                "-v",
                f"{pjsip_conf}:/etc/asterisk/pjsip.conf:ro",
                "-v",
                f"{extensions_conf}:/etc/asterisk/extensions.conf:ro",
                "-v",
                f"{rtp_conf}:/etc/asterisk/rtp.conf:ro",
                "-v",
                f"{logger_conf}:/etc/asterisk/logger.conf:ro",
                "andrius/asterisk:latest",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        await _wait_asterisk_ready(c_ast, timeout_s=45.0)
        # Allow livekit/sip psrpc registration in Valkey to settle
        await asyncio.sleep(1.5)

        app = gateway_app(
            auth_mode="enforced",
            cookie_secure=False,
            jwt_secret="ast-jwt-secret-32-chars-minimum-ok!!",
            session_token_secret="ast-sess-secret-32-chars-minimum-ok!",
            internal_auth_secret="ast-internal-secret-32-chars-min-ok!",
            gateway_public_url=gw_base,
            gateway_internal_url=gw_base,
            allowed_internal_hosts="127.0.0.1,localhost",
            livekit_enabled=True,
            livekit_url=f"ws://127.0.0.1:{lk_http_port}",
            livekit_internal_url=f"ws://127.0.0.1:{lk_http_port}",
            livekit_api_key=lk_key,
            livekit_api_secret=lk_secret,
            admin_email="admin@voiceplane.local",
            admin_password="StrongAdminPassword123!",
        )
        live_server(app, port=gw_port, host="0.0.0.0")

        ns = "voiceplane-agents"
        agent = await k8s.upsert_agent(
            "ast-bot",
            VoiceAgentSpec(image="voiceplane/example-livekit-agent:dev"),
            namespace=ns,
        )
        await register_warm_pod(
            ns, "ast-bot", agent.revision, "ast-bot-pod-1",
            pod_ip="127.0.0.1", runner_port=runner_port, current=True,
        )
        await register_warm_pod(
            ns, "ast-bot", agent.revision, "ast-bot-pod-2",
            pod_ip="127.0.0.1", runner_port=runner_port, current=False,
        )

        loop = asyncio.get_running_loop()
        async with httpx.AsyncClient(base_url=gw_base, timeout=20.0) as client:
            login_r = await client.post(
                "/auth/login",
                json={"email": "admin@voiceplane.local", "password": "StrongAdminPassword123!"},
            )
            assert login_r.status_code == 200, login_r.text
            hdrs = {"Authorization": f"Bearer {login_r.cookies['voiceplane_session']}"}

            # 1. Create Digest-Auth Inbound Trunk, Dispatch Rule, and Digest-Auth Outbound Trunk
            in_r = await client.post(
                "/v1/sip/trunks",
                json={
                    "name": "asterisk-inbound-digest",
                    "numbers": ["+15551234567"],
                    "authUsername": "vp-in-user",
                    "authPassword": "vp-in-secret",
                    "namespace": ns,
                },
                headers=hdrs,
            )
            assert in_r.status_code == 200, in_r.text
            in_trunk_id = in_r.json()["sip_trunk_id"]

            rule_r = await client.post(
                "/v1/sip/dispatch-rules",
                json={
                    "name": "asterisk-dispatch",
                    "roomPrefix": "sip-ast-",
                    "trunkIds": [in_trunk_id],
                    "agentName": "ast-bot",
                    "namespace": ns,
                },
                headers=hdrs,
            )
            assert rule_r.status_code == 200, rule_r.text

            out_r = await client.post(
                "/v1/sip/outbound-trunks",
                json={
                    "name": "asterisk-outbound-digest",
                    "address": "asterisk:5060",
                    "numbers": ["+15550001111"],
                    "transport": "udp",
                    "authUsername": "vp-out-user",
                    "authPassword": "vp-out-secret",
                    "namespace": ns,
                },
                headers=hdrs,
            )
            assert out_r.status_code == 200, out_r.text
            out_trunk_id = out_r.json()["sip_trunk_id"]

            # 2. INBOUND CALL FROM ASTERISK (407 Digest Auth + 200 OK Answer + Real RTP Audio!)
            orig = _docker_exec(
                c_ast,
                "asterisk",
                "-rx",
                "channel originate PJSIP/+15551234567@livekit-trunk extension s@inbound-caller",
            )
            assert orig.returncode == 0, orig.stderr + orig.stdout

            deadline = loop.time() + 20.0
            while len(activations) < 1 and loop.time() < deadline:
                await asyncio.sleep(0.1)
            assert len(activations) >= 1, (
                "Asterisk inbound call (with Digest Auth) never dispatched bot.\n"
                f"Asterisk logs:\n{_docker_logs(c_ast)}\n"
                f"SIP logs:\n{_docker_logs(c_sip)}"
            )
            in_sid = str(activations[0]["sessionId"])
            in_bot = _RealLiveKitBotParticipant(
                url=f"ws://127.0.0.1:{lk_http_port}",
                token=str(activations[0]["livekitToken"]),
            )
            await in_bot.connect()
            bots_by_session[in_sid] = in_bot

            # Wait until real 1004Hz Milliwatt RTP audio arrives at our LiveKit WebRTC bot
            audio_deadline = loop.time() + 15.0
            while in_bot.max_rx_rms < 500.0 and loop.time() < audio_deadline:
                await asyncio.sleep(0.1)
            assert in_bot.max_rx_rms >= 500.0, (
                f"Did not receive real RTP Milliwatt audio (frames={in_bot.rx_audio_frames}, "
                f"max_rms={in_bot.max_rx_rms:.1f}).\n"
                f"Asterisk logs:\n{_docker_logs(c_ast)}\n"
                f"SIP logs:\n{_docker_logs(c_sip)}"
            )
            assert "VOICEPLANE_INBOUND_CALL_CONNECTED=1" in _docker_logs(c_ast)
            await in_bot.close()

            # 3. OUTBOUND DIALOUT TO ASTERISK (401 Digest Auth + Bidirectional RFC 4733 DTMF!)
            dial_r = await client.post(
                "/v1/agents/ast-bot/dialout",
                json={
                    "provider": "livekit_sip",
                    "toNumber": "+15559876543",
                    "fromNumber": "+15550001111",
                    "sipTrunkId": out_trunk_id,
                    "namespace": ns,
                },
                headers=hdrs,
            )
            assert dial_r.status_code == 200, (
                f"Outbound dialout to Asterisk failed ({dial_r.status_code}): {dial_r.text}\n"
                f"Asterisk logs:\n{_docker_logs(c_ast)}\n"
                f"SIP logs:\n{_docker_logs(c_sip)}"
            )
            out_sid = str(dial_r.json()["sessionId"])
            out_act = next(a for a in activations if str(a["sessionId"]) == out_sid)
            out_bot = _RealLiveKitBotParticipant(
                url=f"ws://127.0.0.1:{lk_http_port}",
                token=str(out_act["livekitToken"]),
            )
            await out_bot.connect()
            bots_by_session[out_sid] = out_bot

            # 3a. Verify Caller -> Bot real RFC 4733 DTMF ("7", "9") from Asterisk SendDTMF(79)
            dtmf_deadline = loop.time() + 15.0
            while "".join(out_bot.received_dtmf) != "79" and loop.time() < dtmf_deadline:
                await asyncio.sleep(0.1)
            assert "".join(out_bot.received_dtmf) == "79", (
                f"Expected RFC 4733 DTMF '79' from Asterisk, got {out_bot.received_dtmf!r}.\n"
                f"Asterisk logs:\n{_docker_logs(c_ast)}\n"
                f"SIP logs:\n{_docker_logs(c_sip)}"
            )

            # 3b. Verify Gateway -> Runner -> LiveKit -> Asterisk real RFC 4733 DTMF ("42")
            send_r = await client.post(
                f"/v1/sessions/{out_sid}/dtmf",
                json={"digits": "42"},
                headers=hdrs,
            )
            assert send_r.status_code == 200, send_r.text

            ast_dtmf_deadline = loop.time() + 15.0
            while (
                "VOICEPLANE_ASTERISK_GOT_DTMF=42" not in _docker_logs(c_ast)
                and loop.time() < ast_dtmf_deadline
            ):
                await asyncio.sleep(0.2)
            assert "VOICEPLANE_ASTERISK_GOT_DTMF=42" in _docker_logs(c_ast), (
                f"Asterisk Read() did not receive RFC 4733 DTMF '42'.\n"
                f"Asterisk logs:\n{_docker_logs(c_ast)}\n"
                f"SIP logs:\n{_docker_logs(c_sip)}"
            )

            # 4. FULL 3-LEG COLD TRANSFER INSIDE ASTERISK (REFER -> extension 2000 answers!)
            xfer_r = await client.post(
                f"/v1/sessions/{out_sid}/transfer",
                json={"mode": "cold", "transferTo": "sip:2000@asterisk"},
                headers=hdrs,
            )
            assert xfer_r.status_code == 200, (
                f"Asterisk cold transfer failed ({xfer_r.status_code}): {xfer_r.text}\n"
                f"Asterisk logs:\n{_docker_logs(c_ast)}\n"
                f"SIP logs:\n{_docker_logs(c_sip)}"
            )
            xfer_deadline = loop.time() + 15.0
            while (
                "VOICEPLANE_TRANSFER_TARGET_ANSWERED=2000" not in _docker_logs(c_ast)
                and loop.time() < xfer_deadline
            ):
                await asyncio.sleep(0.2)
            assert "VOICEPLANE_TRANSFER_TARGET_ANSWERED=2000" in _docker_logs(c_ast), (
                f"Asterisk transfer target exten 2000 never answered.\n"
                f"Asterisk logs:\n{_docker_logs(c_ast)}\n"
                f"SIP logs:\n{_docker_logs(c_sip)}"
            )
    finally:
        for bot in list(bots_by_session.values()):
            await bot.close()
        _docker_rm(c_ast, c_sip, c_lk, c_valkey)
        subprocess.run(
            ["docker", "network", "rm", net_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        shutil.rmtree(tmpdir, ignore_errors=True)
