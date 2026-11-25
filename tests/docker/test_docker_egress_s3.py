"""Real-container LiveKit Egress -> S3 (RustFS) call recording integration test.

Runs real ``valkey/valkey:9.2-alpine``, ``rustfs/rustfs:latest`` (Apache-2.0 S3-compatible
object store), ``livekit/livekit-server:v1.13.11``, and ``livekit/egress:v1.15.0`` (matching the
Helm chart's ``EGRESS_CONFIG_BODY``) with a real ``livekit.rtc.Room`` audio publisher to verify:

1. Voiceplane ``POST /v1/public/egress-bot/start`` creates a LiveKit session + room.
2. A real WebRTC participant publishes a 440Hz PCM audio track into the LiveKit room.
3. Voiceplane ``POST /v1/sessions/{session_id}/recording/start?audio_only=true`` invokes real
   ``StartRoomCompositeEgress`` and stores ``egressIds`` on the session record.
4. Voiceplane ``POST /v1/sessions/{session_id}/recording/{egress_id}/stop`` invokes real
   ``StopEgress`` cleanly.
5. A real, non-empty Ogg Opus recording (starting with ``OggS`` magic bytes) is uploaded to the
   S3 bucket ``voiceplane-recordings``.

Opt-in via ``VOICEPLANE_DOCKER_TESTS=1`` (or ``make test-docker``).
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import math
import os
import shutil
import socket
import struct
import subprocess
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from contextlib import suppress
from datetime import UTC, datetime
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


# ---------------------------------------------------------------------------
# Minimal AWS SigV4 S3 client (stdlib only, no boto3 dependency)
# ---------------------------------------------------------------------------


def _sigv4_headers(
    *,
    method: str,
    host: str,
    path: str,
    query: str = "",
    payload: bytes = b"",
    access_key: str,
    secret_key: str,
    region: str = "us-east-1",
    service: str = "s3",
) -> dict[str, str]:
    now = datetime.now(UTC)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(payload).hexdigest()

    canonical_uri = urllib.parse.quote(path, safe="/~-._")
    if query:
        pairs = sorted(urllib.parse.parse_qsl(query, keep_blank_values=True))
        canonical_query = "&".join(
            f"{urllib.parse.quote(k, safe='~-._')}={urllib.parse.quote(v, safe='~-._')}"
            for k, v in pairs
        )
    else:
        canonical_query = ""

    canonical_headers = (
        f"host:{host}\n"
        f"x-amz-content-sha256:{payload_hash}\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_req = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers,
            payload_hash,
        ]
    )
    scope = f"{date_stamp}/{region}/{service}/aws4_request"
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_req.encode()).hexdigest()]
    )

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_date = _sign(f"AWS4{secret_key}".encode(), date_stamp)
    k_region = _sign(k_date, region)
    k_service = _sign(k_region, service)
    k_signing = _sign(k_service, "aws4_request")
    sig = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    return {
        "Host": host,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={sig}"
        ),
    }


async def _s3_request(
    client: httpx.AsyncClient,
    *,
    method: str,
    s3_port: int,
    path: str,
    query: str = "",
    payload: bytes = b"",
    access_key: str,
    secret_key: str,
) -> httpx.Response:
    host = f"127.0.0.1:{s3_port}"
    hdrs = _sigv4_headers(
        method=method,
        host=host,
        path=path,
        query=query,
        payload=payload,
        access_key=access_key,
        secret_key=secret_key,
    )
    url = f"http://{host}{path}" + (f"?{query}" if query else "")
    return await client.request(method, url, headers=hdrs, content=payload)


async def test_docker_livekit_egress_s3_call_recording(
    gateway_app, k8s, register_warm_pod, live_server
) -> None:
    lk_http_port = _free_tcp_port()
    lk_rtc_tcp = _free_tcp_port()
    s3_port = _free_tcp_port()
    gw_port = _free_tcp_port()
    runner_port = _free_tcp_port()

    lk_key = "vp_egress_test_key"
    lk_secret = "vp_egress_test_secret_at_least_32_characters_long!!"
    s3_access = "rustfsadmin"
    s3_secret = "rustfsadmin"
    bucket = "voiceplane-recordings"
    gw_base = f"http://127.0.0.1:{gw_port}"

    net_name = f"vp-it-egnet-{lk_http_port}"
    c_valkey = f"vp-it-eg-valkey-{lk_http_port}"
    c_s3 = f"vp-it-eg-s3-{lk_http_port}"
    c_lk = f"vp-it-eg-lk-{lk_http_port}"
    c_egress = f"vp-it-eg-egress-{lk_http_port}"
    _docker_rm(c_egress, c_lk, c_s3, c_valkey)
    subprocess.run(
        ["docker", "network", "rm", net_name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )

    tmpdir = Path(tempfile.mkdtemp(prefix="vp-egress-"))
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
logging:
  level: info
""",
        encoding="utf-8",
    )
    os.chmod(lk_cfg_path, 0o644)

    egress_cfg_body = f"""
api_key: "{lk_key}"
api_secret: "{lk_secret}"
ws_url: "ws://livekit:7880"
enable_chrome_sandbox: false
redis:
  address: "valkey:6379"
storage:
  s3:
    access_key: "{s3_access}"
    secret: "{s3_secret}"
    region: "us-east-1"
    endpoint: "http://s3:9000"
    bucket: "{bucket}"
    force_path_style: true
logging:
  level: info
"""

    # Minimal fake runner for /activate
    runner_app = FastAPI()

    @runner_app.post("/activate")
    async def runner_activate(request: Request) -> dict[str, Any]:
        body = await request.json()
        return {"activated": True, "sessionId": body.get("sessionId")}

    @runner_app.post("/stop")
    async def runner_stop() -> dict[str, bool]:
        return {"stopped": True}

    live_server(runner_app, port=runner_port)

    room = rtc.Room()
    pump_task: asyncio.Task[Any] | None = None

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
                c_s3,
                "--network",
                net_name,
                "--network-alias",
                "s3",
                "-p",
                f"127.0.0.1:{s3_port}:9000",
                "-e",
                f"RUSTFS_ACCESS_KEY={s3_access}",
                "-e",
                f"RUSTFS_SECRET_KEY={s3_secret}",
                "rustfs/rustfs:latest",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        await _wait_http_ready(f"http://127.0.0.1:{s3_port}/", timeout_s=30.0)

        # Create the S3 recordings bucket
        async with httpx.AsyncClient(timeout=10.0) as s3c:
            mk = await _s3_request(
                s3c,
                method="PUT",
                s3_port=s3_port,
                path=f"/{bucket}",
                access_key=s3_access,
                secret_key=s3_secret,
            )
            assert mk.status_code in (200, 204, 409), (
                f"Create bucket failed: {mk.status_code} {mk.text}"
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
                c_egress,
                "--network",
                net_name,
                "--shm-size=512m",
                "-e",
                f"EGRESS_CONFIG_BODY={egress_cfg_body}",
                "livekit/egress:v1.15.0",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        # Wait until livekit/egress logs "service ready"
        loop = asyncio.get_running_loop()
        eg_deadline = loop.time() + 45.0
        while "service ready" not in _docker_logs(c_egress) and loop.time() < eg_deadline:
            await asyncio.sleep(0.5)
        assert "service ready" in _docker_logs(c_egress), (
            f"livekit/egress never became ready.\nLogs:\n{_docker_logs(c_egress)}"
        )

        app = gateway_app(
            auth_mode="enforced",
            cookie_secure=False,
            jwt_secret="eg-jwt-secret-32-chars-minimum-ok!!!",
            session_token_secret="eg-sess-secret-32-chars-minimum-ok!!",
            internal_auth_secret="eg-internal-secret-32-chars-min-ok!!",
            gateway_public_url=gw_base,
            gateway_internal_url=gw_base,
            allowed_internal_hosts="127.0.0.1,localhost",
            livekit_enabled=True,
            livekit_egress_enabled=True,
            livekit_url=f"ws://127.0.0.1:{lk_http_port}",
            livekit_internal_url=f"ws://127.0.0.1:{lk_http_port}",
            livekit_api_key=lk_key,
            livekit_api_secret=lk_secret,
            public_api_keys="pk_egress_docker_test_key_32_chars_min!!",
            admin_email="admin@voiceplane.local",
            admin_password="StrongAdminPassword123!",
        )
        live_server(app, port=gw_port)

        ns = "voiceplane-agents"
        agent = await k8s.upsert_agent(
            "egress-bot",
            VoiceAgentSpec(image="voiceplane/example-livekit-agent:dev"),
            namespace=ns,
        )
        await register_warm_pod(
            ns, "egress-bot", agent.revision, "egress-bot-pod-1",
            pod_ip="127.0.0.1", runner_port=runner_port, current=True,
        )

        async with httpx.AsyncClient(base_url=gw_base, timeout=25.0) as client:
            login_r = await client.post(
                "/auth/login",
                json={"email": "admin@voiceplane.local", "password": "StrongAdminPassword123!"},
            )
            assert login_r.status_code == 200, login_r.text
            admin_hdrs = {"Authorization": f"Bearer {login_r.cookies['voiceplane_session']}"}
            pub_hdrs = {"Authorization": "Bearer pk_egress_docker_test_key_32_chars_min!!"}

            # 1. Start a real LiveKit session via Voiceplane Gateway
            start_r = await client.post(
                "/v1/public/egress-bot/start",
                json={"transport": "livekit"},
                headers=pub_hdrs,
            )
            assert start_r.status_code == 200, start_r.text
            sess = start_r.json()
            session_id = sess["sessionId"]

            # 2. Join room with real livekit.rtc participant and publish a 440Hz audio track
            await room.connect(sess["livekitUrl"], sess["livekitToken"])
            source = rtc.AudioSource(sample_rate=48000, num_channels=1)
            local_track = rtc.LocalAudioTrack.create_audio_track("caller-mic", source)
            await room.local_participant.publish_track(
                local_track,
                rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE),
            )

            async def _pump_audio() -> None:
                sr = 48000
                frame_samples = 960
                phase = 0.0
                step = 2.0 * math.pi * 440.0 / sr
                while True:
                    buf = bytearray(frame_samples * 2)
                    for i in range(frame_samples):
                        struct.pack_into("<h", buf, i * 2, int(8000 * math.sin(phase)))
                        phase += step
                    await source.capture_frame(
                        rtc.AudioFrame(
                            data=bytes(buf),
                            sample_rate=sr,
                            num_channels=1,
                            samples_per_channel=frame_samples,
                        )
                    )
                    await asyncio.sleep(0.018)

            pump_task = asyncio.create_task(_pump_audio())
            await asyncio.sleep(0.5)

            # 3. Trigger LiveKit Egress audio-only OGG recording via Voiceplane API
            rec_r = await client.post(
                f"/v1/sessions/{session_id}/recording/start?audio_only=true",
                headers=admin_hdrs,
            )
            assert rec_r.status_code == 200, (
                f"Start recording failed ({rec_r.status_code}): {rec_r.text}\n"
                f"Egress logs:\n{_docker_logs(c_egress)}"
            )
            egress_id = rec_r.json().get("egress_id")
            assert isinstance(egress_id, str) and egress_id.startswith("EG_")

            # Let Egress record 3 seconds of live 440Hz audio
            await asyncio.sleep(3.0)

            # 4. Stop LiveKit Egress via Voiceplane API
            stop_r = await client.post(
                f"/v1/sessions/{session_id}/recording/{egress_id}/stop",
                headers=admin_hdrs,
            )
            assert stop_r.status_code == 200, (
                f"Stop recording failed ({stop_r.status_code}): {stop_r.text}\n"
                f"Egress logs:\n{_docker_logs(c_egress)}"
            )

        # 5. Poll S3 bucket and verify a real OggS audio file was uploaded!
        async with httpx.AsyncClient(timeout=10.0) as s3c:
            found_key: str | None = None
            upload_deadline = loop.time() + 25.0
            while loop.time() < upload_deadline:
                ls = await _s3_request(
                    s3c,
                    method="GET",
                    s3_port=s3_port,
                    path=f"/{bucket}",
                    query="list-type=2",
                    access_key=s3_access,
                    secret_key=s3_secret,
                )
                assert ls.status_code == 200, ls.text
                root = ET.fromstring(ls.text)
                keys = [
                    el.text
                    for el in root.iter()
                    if el.tag.endswith("Key") and el.text and el.text.endswith(".ogg")
                ]
                if keys:
                    found_key = keys[0]
                    break
                await asyncio.sleep(0.5)

            assert found_key is not None, (
                f"No .ogg recording uploaded to S3 bucket '{bucket}'.\n"
                f"Egress logs:\n{_docker_logs(c_egress)}\n"
                f"S3 logs:\n{_docker_logs(c_s3)}"
            )
            obj = await _s3_request(
                s3c,
                method="GET",
                s3_port=s3_port,
                path=f"/{bucket}/{found_key}",
                access_key=s3_access,
                secret_key=s3_secret,
            )
            assert obj.status_code == 200
            assert len(obj.content) > 1000, f"Recording too small: {len(obj.content)} bytes"
            assert obj.content.startswith(b"OggS"), (
                f"Uploaded file is not a valid Ogg container: {obj.content[:16]!r}"
            )
    finally:
        if pump_task is not None:
            pump_task.cancel()
            with suppress(asyncio.CancelledError):
                await pump_task
        with suppress(Exception):
            await room.disconnect()
        _docker_rm(c_egress, c_lk, c_s3, c_valkey)
        subprocess.run(
            ["docker", "network", "rm", net_name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        shutil.rmtree(tmpdir, ignore_errors=True)
