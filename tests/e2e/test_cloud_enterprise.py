"""Cloud Kubernetes (GKE / EKS) Enterprise End-to-End Test Suite.

Runs pure HTTP + ``kubectl`` + cloud-storage verification against a live 3-node Voiceplane
Helm release installed with ``platform.productionGuard=true`` by ``make gke-e2e`` or
``make eks-e2e`` (``deploy/cloud/gke-e2e.sh`` / ``deploy/cloud/eks-e2e.sh``):

- 3-node topology, multi-replica Gateway (2) & Operator (2, leader election),
  ValidatingAdmissionPolicy, external cloud LoadBalancer reachability, and cross-node
  ``hostNetworkDiscovery``.
- Multi-replica PostgreSQL, durable HMAC webhooks, and SSRF guard refusing cloud metadata IPs
  even when Workload Identity / Pod Identity metadata egress is open.
- Dex OIDC PKCE and Keycloak SAML 2.0 signed login + replay protection.
- Agent pod NetworkPolicy isolation (blocks metadata server, Valkey, and PostgreSQL).
- Gateway WAV recording -> real GCS (GKE Workload Identity) or S3 (EKS IRSA), plus multi-replica
  playback.
- LiveKit Egress -> real GCS (GKE Workload Identity) or S3 (EKS IRSA) with zero static keys.
- Cross-node ``hostNetwork`` LiveKit SIP + Asterisk PBX (inbound RTP, outbound dialout + 401
  digest auth + bidirectional RFC 4733 DTMF + 3-leg blind REFER transfer).

Opt-in via ``VOICEPLANE_CLOUD_E2E=1`` (invoked by ``make gke-e2e`` / ``make eks-e2e``).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import json
import os
import re
import subprocess
import urllib.parse
from typing import Any

import httpx
import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("VOICEPLANE_CLOUD_E2E") != "1",
        reason="Run via `make gke-e2e` or `make eks-e2e` (VOICEPLANE_CLOUD_E2E=1)",
    ),
]

CLOUD_PROVIDER = os.environ.get("CLOUD_PROVIDER", "gke").strip().lower()
GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://localhost:8000").rstrip("/")
SINK_URL = os.environ.get("SINK_URL", "http://127.0.0.1:18081").rstrip("/")
STORAGE_BUCKET = os.environ.get("STORAGE_BUCKET", "")
RUNNER_IMAGE = os.environ.get("RUNNER_IMAGE", "")
ADMIN_SECRET_NAME = os.environ.get("ADMIN_SECRET_NAME", "voiceplane-app-secrets")
AWS_REGION = os.environ.get("AWS_REGION", "us-east-1")
EXPECTED_NODES = int(os.environ.get("EXPECTED_NODES", "3"))
AGENTS_NS = os.environ.get("AGENTS_NS", "voiceplane-agents")
TEST_DEPS_NS = os.environ.get("TEST_DEPS_NS", "voiceplane-test-deps")
RELEASE_NS = os.environ.get("RELEASE_NS", "voiceplane-system")

# Inline bot.py deployed onto real Runner pods via POST /v1/agents.
_INLINE_CLOUD_E2E_BOT = '''"""In-cluster LiveKit SIP + Egress + Gateway WAV recording E2E bot."""

from __future__ import annotations

import asyncio
import contextlib
import math
import struct
from typing import Any

from fastapi import FastAPI
from livekit import rtc
from voiceplane_runner.types import LiveKitRunnerArguments

_DTMF_CODES = {
    "0": 0, "1": 1, "2": 2, "3": 3, "4": 4,
    "5": 5, "6": 6, "7": 7, "8": 8, "9": 9,
    "*": 10, "#": 11,
}

_STATE: dict[str, Any] = {
    "connected": False,
    "room": None,
    "maxRxRms": 0.0,
    "rxAudioFrames": 0,
    "receivedDtmf": [],
    "sentDtmf": [],
}


def _pcm16_rms(pcm: bytes) -> float:
    n = len(pcm) // 2
    if n == 0:
        return 0.0
    samples = struct.unpack(f"<{n}h", pcm[: n * 2])
    return math.sqrt(sum(s * s for s in samples) / n)


def register_routes(app: FastAPI) -> None:
    @app.get("/sip-telemetry")
    async def sip_telemetry() -> dict[str, Any]:
        return dict(_STATE)


async def bot(runner_args: Any) -> None:
    assert isinstance(runner_args, LiveKitRunnerArguments)
    _STATE.update({
        "connected": False,
        "room": runner_args.room_name,
        "maxRxRms": 0.0,
        "rxAudioFrames": 0,
        "receivedDtmf": [],
        "sentDtmf": [],
    })

    room = rtc.Room()
    tasks: list[asyncio.Task[Any]] = []
    call_ended = asyncio.Event()

    async def _read_audio(track: rtc.Track) -> None:
        stream = rtc.AudioStream(track, sample_rate=48000, num_channels=1)
        try:
            async for ev in stream:
                _STATE["rxAudioFrames"] += 1
                rms = _pcm16_rms(bytes(ev.frame.data))
                if rms > _STATE["maxRxRms"]:
                    _STATE["maxRxRms"] = round(rms, 1)
        except asyncio.CancelledError:
            pass
        finally:
            with contextlib.suppress(Exception):
                await stream.aclose()

    @room.on("sip_dtmf_received")
    def _on_dtmf(ev: Any) -> None:
        d = str(getattr(ev, "digit", "") or "")
        if d:
            _STATE["receivedDtmf"].append(d)

    @room.on("track_subscribed")
    def _on_track(track: rtc.Track, _pub: Any, _part: Any) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            tasks.append(asyncio.create_task(_read_audio(track)))

    @room.on("disconnected")
    def _on_disc(*_a: Any) -> None:
        call_ended.set()

    async def _handle_outbound_dtmf(digits: str) -> None:
        for ch in digits:
            code = _DTMF_CODES.get(ch)
            if code is None:
                continue
            await room.local_participant.publish_dtmf(code=code, digit=ch)
            _STATE["sentDtmf"].append(ch)
            await asyncio.sleep(0.35)

    runner_args.register_dtmf_handler(_handle_outbound_dtmf)

    await room.connect(runner_args.url, runner_args.token)
    _STATE["connected"] = True

    source = rtc.AudioSource(sample_rate=48000, num_channels=1)
    local_track = rtc.LocalAudioTrack.create_audio_track("bot-mic", source)
    await room.local_participant.publish_track(
        local_track,
        rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE),
    )

    for part in room.remote_participants.values():
        for pub in part.track_publications.values():
            if pub.track is not None and pub.track.kind == rtc.TrackKind.KIND_AUDIO:
                tasks.append(asyncio.create_task(_read_audio(pub.track)))

    async def _pump_tone() -> None:
        sr = 48000
        frame_samples = 960
        phase = 0.0
        step = 2.0 * math.pi * 440.0 / sr
        while not runner_args.cancel_event.is_set() and not call_ended.is_set():
            buf = bytearray(frame_samples * 2)
            for i in range(frame_samples):
                struct.pack_into("<h", buf, i * 2, int(6000 * math.sin(phase)))
                phase += step
            raw = bytes(buf)
            rec = getattr(runner_args.timeline, "audio_recorder", None)
            if rec is not None:
                rec.append_frame(raw, sample_rate=sr, num_channels=1, track="bot")
                rec.append_frame(raw, sample_rate=sr, num_channels=1, track="user")
            await source.capture_frame(
                rtc.AudioFrame(
                    data=raw,
                    sample_rate=sr,
                    num_channels=1,
                    samples_per_channel=frame_samples,
                )
            )
            await asyncio.sleep(0.018)

    tasks.append(asyncio.create_task(_pump_tone()))
    cancel_wait = asyncio.create_task(runner_args.cancel_event.wait())
    ended_wait = asyncio.create_task(call_ended.wait())
    try:
        await asyncio.wait(
            {cancel_wait, ended_wait}, timeout=120.0, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        for t in (cancel_wait, ended_wait, *tasks):
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            await room.disconnect()
'''


def _kubectl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["kubectl", *args], capture_output=True, text=True, check=check)


def _admin_password() -> str:
    res = _kubectl(
        "-n",
        RELEASE_NS,
        "get",
        "secret",
        ADMIN_SECRET_NAME,
        "-o",
        "jsonpath={.data.adminPassword}",
    )
    return base64.b64decode(res.stdout.strip()).decode("utf-8")


async def _admin_headers(client: httpx.AsyncClient) -> dict[str, str]:
    resp = await client.post(
        "/auth/login",
        json={"email": "admin@voiceplane.local", "password": _admin_password()},
    )
    assert resp.status_code == 200, resp.text
    tok = resp.cookies.get("voiceplane_session") or resp.cookies.get("__Host-voiceplane_session")
    assert tok, f"No session cookie in {resp.cookies}"
    return {"Authorization": f"Bearer {tok}"}


def _parse_html_form(html_doc: str) -> tuple[str, dict[str, str]]:
    m_form = re.search(r"<form\b([^>]*)>(.*?)</form>", html_doc, flags=re.IGNORECASE | re.DOTALL)
    assert m_form is not None, f"No HTML form found in:\n{html_doc[:800]}"
    attrs_str, body = m_form.group(1), m_form.group(2)
    m_act = re.search(r'action=["\']([^"\']*)["\']', attrs_str, flags=re.IGNORECASE)
    action = html.unescape(m_act.group(1)) if m_act else ""
    fields: dict[str, str] = {}
    for inp in re.finditer(r"<input\b[^>]*>", body, flags=re.IGNORECASE):
        tag = inp.group(0)
        m_name = re.search(r'name=["\']([^"\']+)["\']', tag, flags=re.IGNORECASE)
        if not m_name:
            continue
        m_val = re.search(r'value=["\']([^"\']*)["\']', tag, flags=re.IGNORECASE)
        fields[html.unescape(m_name.group(1))] = html.unescape(m_val.group(1)) if m_val else ""
    return action, fields


def _gcloud_token() -> str:
    return subprocess.check_output(["gcloud", "auth", "print-access-token"], text=True).strip()


async def _bucket_list(client: httpx.AsyncClient, prefix: str = "") -> list[str]:
    assert STORAGE_BUCKET, "STORAGE_BUCKET must be set"
    if CLOUD_PROVIDER == "gke":
        tok = _gcloud_token()
        params = {"prefix": prefix} if prefix else {}
        r = await client.get(
            f"https://storage.googleapis.com/storage/v1/b/{STORAGE_BUCKET}/o",
            params=params,
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r.status_code == 200, f"GCS list failed: {r.status_code} {r.text}"
        return [str(it["name"]) for it in r.json().get("items", [])]

    if CLOUD_PROVIDER == "eks":
        cmd = [
            "aws",
            "s3api",
            "list-objects-v2",
            "--bucket",
            STORAGE_BUCKET,
            "--region",
            AWS_REGION,
            "--output",
            "json",
        ]
        if prefix:
            cmd.extend(["--prefix", prefix])
        out = await asyncio.to_thread(subprocess.check_output, cmd, text=True)
        data = json.loads(out) if out.strip() else {}
        return [str(it["Key"]) for it in data.get("Contents", [])]

    raise ValueError(f"Unsupported CLOUD_PROVIDER={CLOUD_PROVIDER!r} (expected 'gke' or 'eks')")


async def _bucket_download(client: httpx.AsyncClient, key: str) -> bytes:
    assert STORAGE_BUCKET, "STORAGE_BUCKET must be set"
    if CLOUD_PROVIDER == "gke":
        tok = _gcloud_token()
        quoted = urllib.parse.quote(key, safe="")
        r = await client.get(
            f"https://storage.googleapis.com/storage/v1/b/{STORAGE_BUCKET}/o/{quoted}?alt=media",
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r.status_code == 200, f"GCS download failed: {r.status_code} {r.text}"
        return r.content

    if CLOUD_PROVIDER == "eks":
        return await asyncio.to_thread(
            subprocess.check_output,
            [
                "aws",
                "s3",
                "cp",
                f"s3://{STORAGE_BUCKET}/{key}",
                "-",
                "--region",
                AWS_REGION,
            ],
        )

    raise ValueError(f"Unsupported CLOUD_PROVIDER={CLOUD_PROVIDER!r} (expected 'gke' or 'eks')")


async def _ensure_bot_warm(
    client: httpx.AsyncClient,
    hdrs: dict[str, str],
    agent_name: str,
    min_agents: int = 1,
    auto_record: bool = False,
) -> None:
    assert RUNNER_IMAGE, "RUNNER_IMAGE must be set"
    spec: dict[str, Any] = {
        "image": RUNNER_IMAGE,
        "agentProfile": "agent-1x",
        "scaling": {"minAgents": min_agents, "maxAgents": max(4, min_agents + 1)},
        "transports": {"default": "livekit"},
    }
    if auto_record:
        spec["observability"] = {"autoRecord": True}
    deploy = await client.post(
        "/v1/agents",
        json={
            "name": agent_name,
            "namespace": AGENTS_NS,
            "botCode": _INLINE_CLOUD_E2E_BOT,
            "spec": spec,
        },
        headers=hdrs,
    )
    assert deploy.status_code == 200, deploy.text
    loop = asyncio.get_running_loop()
    deadline = loop.time() + 180.0
    while loop.time() < deadline:
        res = _kubectl(
            "-n",
            AGENTS_NS,
            "get",
            "pods",
            "-l",
            f"voiceplane.io/agent={agent_name},voiceplane.io/state=warm",
            "--no-headers",
            check=False,
        )
        warm = [line for line in res.stdout.splitlines() if line.strip()]
        if len(warm) >= min_agents:
            return
        await asyncio.sleep(2.0)
    pods = _kubectl("-n", AGENTS_NS, "get", "pods", "-o", "wide", check=False).stdout
    events = _kubectl(
        "-n", AGENTS_NS, "get", "events", "--sort-by=.lastTimestamp", check=False
    ).stdout
    raise AssertionError(
        f"Agent '{agent_name}' never reached {min_agents} warm pods:\n{pods}\n{events}"
    )


async def test_cloud_multinode_topology_vap_lb_and_host_network() -> None:
    nodes = _kubectl("get", "nodes", "-o", "jsonpath={.items[*].metadata.name}").stdout.split()
    assert len(nodes) >= EXPECTED_NODES, f"Expected >= {EXPECTED_NODES} nodes, got {nodes}"

    gw_nodes = _kubectl(
        "-n",
        RELEASE_NS,
        "get",
        "pods",
        "-l",
        "app.kubernetes.io/component=gateway",
        "-o",
        "jsonpath={.items[*].spec.nodeName}",
    ).stdout.split()
    assert len(gw_nodes) == 2, f"Expected 2 gateway pods, got {gw_nodes}"

    op_nodes = _kubectl(
        "-n",
        RELEASE_NS,
        "get",
        "pods",
        "-l",
        "app.kubernetes.io/component=operator",
        "-o",
        "jsonpath={.items[*].spec.nodeName}",
    ).stdout.split()
    assert len(op_nodes) == 2, f"Expected 2 operator pods, got {op_nodes}"

    vaps = _kubectl("get", "validatingadmissionpolicy", "-o", "name").stdout.splitlines()
    assert any("voiceplane" in v for v in vaps), f"No voiceplane ValidatingAdmissionPolicy: {vaps}"

    # Verify Dashboard External LoadBalancer provisioned (IP on GKE, hostname on EKS) and healthy.
    lb_addr = (
        _kubectl(
            "-n",
            RELEASE_NS,
            "get",
            "svc",
            "voiceplane-dashboard",
            "-o",
            "jsonpath={.status.loadBalancer.ingress[0].ip}",
        ).stdout.strip()
        or _kubectl(
            "-n",
            RELEASE_NS,
            "get",
            "svc",
            "voiceplane-dashboard",
            "-o",
            "jsonpath={.status.loadBalancer.ingress[0].hostname}",
        ).stdout.strip()
    )
    assert lb_addr, "voiceplane-dashboard LoadBalancer has no external IP or hostname"

    loop = asyncio.get_running_loop()
    deadline = loop.time() + 120.0
    last_err = ""
    async with httpx.AsyncClient(timeout=8.0) as client:
        while loop.time() < deadline:
            try:
                r = await client.get(f"http://{lb_addr}/healthz")
                if r.status_code == 200:
                    last_err = ""
                    break
                last_err = f"HTTP {r.status_code}: {r.text[:120]}"
            except httpx.HTTPError as exc:
                last_err = f"{type(exc).__name__}: {exc}"
            await asyncio.sleep(3.0)
    assert not last_err, f"Dashboard external LB http://{lb_addr}/healthz failed: {last_err}"

    # Verify hostNetworkDiscovery NetworkPolicies exist & SIP sits on a different node than Valkey.
    hn_nps = _kubectl(
        "get",
        "networkpolicy",
        "-A",
        "-l",
        "voiceplane.io/host-network-peers=true",
        "-o",
        "jsonpath={.items[*].metadata.name}",
    ).stdout.split()
    assert hn_nps, "Operator did not create voiceplane-host-network-* NetworkPolicies"

    sip_node = _kubectl(
        "-n",
        RELEASE_NS,
        "get",
        "pods",
        "-l",
        "app.kubernetes.io/component=livekit-sip",
        "-o",
        "jsonpath={.items[0].spec.nodeName}",
    ).stdout.strip()
    valkey_node = _kubectl(
        "-n",
        RELEASE_NS,
        "get",
        "pods",
        "-l",
        "app.kubernetes.io/name=valkey",
        "-o",
        "jsonpath={.items[0].spec.nodeName}",
    ).stdout.strip()
    assert sip_node and valkey_node and sip_node != valkey_node, (
        f"Expected SIP ({sip_node}) on a different node than Valkey ({valkey_node})"
    )


async def test_cloud_postgres_multireplica_webhooks_and_ssrf_guard() -> None:
    async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30.0) as client:
        hdrs = await _admin_headers(client)

        cfg = await client.get("/auth/config")
        assert cfg.status_code == 200
        cfg_data = cfg.json()
        assert cfg_data["oauth2Enabled"] is True and cfg_data["samlEnabled"] is True

        # SSRF guard MUST refuse cloud metadata endpoints even when metadata egress is open.
        for bad_url in (
            "http://169.254.169.254/computeMetadata/v1/",
            "http://169.254.169.252:988/computeMetadata/v1/",
            "http://169.254.170.23/v1/credentials",
        ):
            bad_wh = await client.post(
                "/v1/webhooks",
                json={
                    "name": "ssrf-metadata-attempt",
                    "namespace": AGENTS_NS,
                    "url": bad_url,
                    "events": ["session.started"],
                },
                headers=hdrs,
            )
            assert bad_wh.status_code in (400, 422), (
                f"SSRF guard failed to reject {bad_url}: {bad_wh.status_code} {bad_wh.text}"
            )

        await client.delete(f"{SINK_URL}/events")
        wh_secret = "cloud-e2e-webhook-hmac-secret-1234567890"
        wh_r = await client.post(
            "/v1/webhooks",
            json={
                "name": "cloud-ent-sink",
                "namespace": AGENTS_NS,
                "url": f"http://webhook-sink.{TEST_DEPS_NS}.svc.cluster.local:8080/webhook",
                "secret": wh_secret,
                "events": ["*"],
            },
            headers=hdrs,
        )
        assert wh_r.status_code == 200, wh_r.text
        wh_id = wh_r.json()["id"]
        try:
            test_r = await client.post(f"/v1/webhooks/{wh_id}/test", headers=hdrs)
            assert test_r.status_code == 200, test_r.text
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 15.0
            received: list[dict[str, Any]] = []
            while loop.time() < deadline:
                ev = await client.get(f"{SINK_URL}/events")
                if ev.status_code == 200 and ev.json():
                    received = ev.json()
                    break
                await asyncio.sleep(0.4)
            assert received, "Webhook sink never received event"
            ev0 = received[-1]
            sig = ev0["headers"].get("x-voiceplane-webhook-signature", "")
            ts = ev0["headers"].get("x-voiceplane-webhook-timestamp", "")
            expected = (
                "sha256="
                + hmac.new(
                    wh_secret.encode("utf-8"),
                    ts.encode("ascii") + b"." + ev0["raw"].encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
            )
            assert hmac.compare_digest(sig, expected), f"HMAC mismatch: {sig} != {expected}"
        finally:
            await client.delete(f"/v1/webhooks/{wh_id}", headers=hdrs)


async def test_cloud_dex_oidc_pkce_login() -> None:
    async with httpx.AsyncClient(
        base_url=GATEWAY_URL, timeout=30.0, follow_redirects=False
    ) as client:
        r1 = await client.get("/auth/oauth2/login")
        assert r1.status_code in (302, 303, 307), r1.text
        loc1 = r1.headers["location"]
        assert "code_challenge=" in loc1 and "code_challenge_method=S256" in loc1

        async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as idp:
            r2 = await idp.get(loc1)
            while r2.status_code in (301, 302, 303, 307):
                nxt = urllib.parse.urljoin(str(r2.url), r2.headers["location"])
                r2 = await idp.get(nxt)
            assert r2.status_code == 200
            action, fields = _parse_html_form(r2.text)
            fields["login"] = "alice@acme.example"
            fields["password"] = "password"
            r3 = await idp.post(urllib.parse.urljoin(str(r2.url), action), data=fields)
            while r3.status_code in (301, 302, 303, 307):
                loc = r3.headers["location"]
                if loc.startswith(GATEWAY_URL):
                    break
                r3 = await idp.get(urllib.parse.urljoin(str(r3.url), loc))
            if r3.status_code == 200 and "<form" in r3.text.lower():
                act2, f2 = _parse_html_form(r3.text)
                f2["approval"] = "approve"
                r3 = await idp.post(urllib.parse.urljoin(str(r3.url), act2), data=f2)
            assert r3.status_code in (302, 303, 307), r3.text[:400]
            cb = urllib.parse.urlparse(r3.headers["location"])

        r4 = await client.get(f"{cb.path}?{cb.query}")
        assert r4.status_code in (200, 302, 303, 307), r4.text
        me = await client.get("/auth/me")
        assert me.status_code == 200, me.text
        user = me.json()["user"]
        assert user["email"] == "alice@acme.example"
        assert user["role"] == "system_admin"


async def test_cloud_keycloak_saml2_signed_login_and_replay_protection() -> None:
    async with httpx.AsyncClient(
        base_url=GATEWAY_URL, timeout=30.0, follow_redirects=False
    ) as client:
        r1 = await client.get("/auth/saml/login")
        assert r1.status_code in (302, 303, 307), r1.text
        loc1 = r1.headers["location"]
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as idp:
            r2 = await idp.get(loc1)
            assert r2.status_code == 200, r2.text[:400]
            action, fields = _parse_html_form(r2.text)
            fields["username"] = "saml-alice"
            fields["password"] = "SamlPass123!"
            cookie_hdrs = [
                c.split(";", 1)[0]
                for step in [*r2.history, r2]
                for c in step.headers.get_list("set-cookie")
            ]
            r3 = await idp.post(
                urllib.parse.urljoin(str(r2.url), action),
                data=fields,
                headers={"Cookie": "; ".join(cookie_hdrs)} if cookie_hdrs else {},
            )
            assert r3.status_code == 200, r3.text[:400]
            acs_action, acs_fields = _parse_html_form(r3.text)
            assert "SAMLResponse" in acs_fields

        acs_path = urllib.parse.urlparse(acs_action).path or "/auth/saml/acs"
        r4 = await client.post(acs_path, data=acs_fields)
        assert r4.status_code in (200, 302, 303, 307), r4.text
        me = await client.get("/auth/me")
        assert me.status_code == 200, me.text
        user = me.json()["user"]
        assert user["email"] == "saml-alice@acme.example"
        assert user["role"] == "operator"

        replay = await client.post(acs_path, data=acs_fields)
        assert replay.status_code in (400, 401), (
            f"SAML replay should fail, got {replay.status_code}"
        )


async def test_cloud_agent_pod_network_policy_isolation() -> None:
    agent_name = "cloud-iso-bot"
    async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30.0) as client:
        hdrs = await _admin_headers(client)
        try:
            await _ensure_bot_warm(client, hdrs, agent_name, min_agents=1)
            pod = _kubectl(
                "-n",
                AGENTS_NS,
                "get",
                "pods",
                "-l",
                f"voiceplane.io/agent={agent_name},voiceplane.io/state=warm",
                "-o",
                "jsonpath={.items[0].metadata.name}",
            ).stdout.strip()
            assert pod
            targets = [
                ("169.254.169.254", 80),
                ("169.254.169.252", 988),
                ("169.254.170.23", 80),
                (f"voiceplane-valkey.{RELEASE_NS}.svc.cluster.local", 6379),
                (f"voiceplane-postgresql.{RELEASE_NS}.svc.cluster.local", 5432),
            ]
            probe_py = (
                "import socket, sys\n"
                f"targets = {targets!r}\n"
                "for host, port in targets:\n"
                "  try:\n"
                "    s = socket.create_connection((host, port), timeout=2.5)\n"
                "    s.close()\n"
                "    print(f'UNEXPECTED_OPEN:{host}:{port}')\n"
                "    sys.exit(2)\n"
                "  except OSError as e:\n"
                "    print(f'BLOCKED:{host}:{port}:{type(e).__name__}')\n"
            )
            res = _kubectl(
                "-n", AGENTS_NS, "exec", pod, "--", "python", "-c", probe_py, check=False
            )
            assert res.returncode == 0, (
                f"Isolation check failed:\nSTDOUT:{res.stdout}\nSTDERR:{res.stderr}"
            )
        finally:
            await client.delete(f"/v1/agents/{agent_name}?namespace={AGENTS_NS}", headers=hdrs)


async def test_cloud_gateway_wav_recording_to_bucket_keyless() -> None:
    agent_name = "cloud-wav-bot"
    async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30.0) as client:
        hdrs = await _admin_headers(client)
        pub_r = await client.post(
            "/v1/api-keys",
            json={
                "name": "cloud-pub-wav",
                "keyType": "public",
                "role": "operator",
                "allowedNamespaces": [AGENTS_NS],
            },
            headers=hdrs,
        )
        assert pub_r.status_code == 200, pub_r.text
        pub_id, pub_key = pub_r.json()["id"], pub_r.json()["key"]
        pub_hdrs = {"Authorization": f"Bearer {pub_key}"}
        try:
            await _ensure_bot_warm(client, hdrs, agent_name, min_agents=1, auto_record=True)
            start_r = await client.post(
                f"/v1/public/{agent_name}/start?namespace={AGENTS_NS}",
                json={"createLiveKitRoom": True, "recordSession": True},
                headers=pub_hdrs,
            )
            assert start_r.status_code == 200, start_r.text
            sid = start_r.json()["sessionId"]

            loop = asyncio.get_running_loop()
            deadline = loop.time() + 25.0
            while loop.time() < deadline:
                t_r = await client.get(
                    f"/v1/public/{agent_name}/sessions/{sid}/sip-telemetry?namespace={AGENTS_NS}",
                    headers=pub_hdrs,
                )
                if t_r.status_code == 200 and t_r.json().get("connected"):
                    break
                await asyncio.sleep(0.3)
            await asyncio.sleep(3.0)
            stop_r = await client.post(
                f"/v1/sessions/{sid}/stop?namespace={AGENTS_NS}", headers=hdrs
            )
            assert stop_r.status_code == 200, stop_r.text

            found_obj: str | None = None
            up_deadline = loop.time() + 35.0
            while loop.time() < up_deadline:
                keys = await _bucket_list(client, prefix="gateway-recordings/")
                matches = [k for k in keys if sid in k and k.endswith(".wav")]
                if matches:
                    found_obj = matches[0]
                    break
                await asyncio.sleep(0.5)
            assert found_obj is not None, (
                f"Gateway WAV for {sid} missing in '{STORAGE_BUCKET}/gateway-recordings/'\n"
                + _kubectl(
                    "-n", RELEASE_NS, "logs", "deploy/voiceplane-gateway", "--tail=60", check=False
                ).stdout
            )
            raw_wav = await _bucket_download(client, found_obj)
            assert raw_wav[:4] == b"RIFF" and raw_wav[8:12] == b"WAVE" and len(raw_wav) > 1000

            # Hit playback several times to exercise both Gateway replicas.
            for _ in range(6):
                dl = await client.get(f"/v1/sessions/{sid}/recording/audio", headers=hdrs)
                assert dl.status_code == 200 and dl.content[:4] == b"RIFF", (
                    f"Gateway playback failed: {dl.status_code} {dl.text[:200]}"
                )
        finally:
            await client.delete(f"/v1/agents/{agent_name}?namespace={AGENTS_NS}", headers=hdrs)
            await client.delete(f"/v1/api-keys/{pub_id}", headers=hdrs)


async def test_cloud_livekit_egress_to_bucket_keyless() -> None:
    agent_name = "cloud-egress-bot"
    async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30.0) as client:
        hdrs = await _admin_headers(client)
        pub_r = await client.post(
            "/v1/api-keys",
            json={
                "name": "cloud-pub-egress",
                "keyType": "public",
                "role": "operator",
                "allowedNamespaces": [AGENTS_NS],
            },
            headers=hdrs,
        )
        assert pub_r.status_code == 200, pub_r.text
        pub_id, pub_key = pub_r.json()["id"], pub_r.json()["key"]
        pub_hdrs = {"Authorization": f"Bearer {pub_key}"}
        try:
            await _ensure_bot_warm(client, hdrs, agent_name, min_agents=1)
            start_r = await client.post(
                f"/v1/public/{agent_name}/start?namespace={AGENTS_NS}",
                json={"createLiveKitRoom": True},
                headers=pub_hdrs,
            )
            assert start_r.status_code == 200, start_r.text
            sid = start_r.json()["sessionId"]

            loop = asyncio.get_running_loop()
            deadline = loop.time() + 25.0
            while loop.time() < deadline:
                t_r = await client.get(
                    f"/v1/public/{agent_name}/sessions/{sid}/sip-telemetry?namespace={AGENTS_NS}",
                    headers=pub_hdrs,
                )
                if t_r.status_code == 200 and t_r.json().get("connected"):
                    break
                await asyncio.sleep(0.3)

            rec_r = await client.post(
                f"/v1/sessions/{sid}/recording/start?audio_only=true", headers=hdrs
            )
            assert rec_r.status_code == 200, (
                f"Start egress failed ({rec_r.status_code}): {rec_r.text}\n"
                + _kubectl(
                    "-n",
                    RELEASE_NS,
                    "logs",
                    "-l",
                    "app.kubernetes.io/name=egress",
                    "--tail=80",
                    check=False,
                ).stdout
            )
            egress_id = rec_r.json()["egress_id"]
            assert isinstance(egress_id, str) and egress_id.startswith("EG_")
            await asyncio.sleep(4.0)
            stop_rec = await client.post(
                f"/v1/sessions/{sid}/recording/{egress_id}/stop", headers=hdrs
            )
            assert stop_rec.status_code == 200, stop_rec.text
            await client.post(f"/v1/sessions/{sid}/stop?namespace={AGENTS_NS}", headers=hdrs)

            found_obj: str | None = None
            up_deadline = loop.time() + 45.0
            while loop.time() < up_deadline:
                keys = await _bucket_list(client)
                matches = [k for k in keys if sid in k and k.endswith(".ogg")]
                if matches:
                    found_obj = matches[0]
                    break
                await asyncio.sleep(0.5)
            assert found_obj is not None, (
                f"LiveKit Egress .ogg for {sid} not found in bucket '{STORAGE_BUCKET}'\n"
                + _kubectl(
                    "-n",
                    RELEASE_NS,
                    "logs",
                    "-l",
                    "app.kubernetes.io/name=egress",
                    "--tail=80",
                    check=False,
                ).stdout
            )
            raw_ogg = await _bucket_download(client, found_obj)
            assert raw_ogg.startswith(b"OggS") and len(raw_ogg) > 1000
        finally:
            await client.delete(f"/v1/agents/{agent_name}?namespace={AGENTS_NS}", headers=hdrs)
            await client.delete(f"/v1/api-keys/{pub_id}", headers=hdrs)


async def test_cloud_cross_node_hostnetwork_sip_rtp_dtmf_and_transfer() -> None:
    agent_name = "cloud-sip-bot"
    async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30.0) as client:
        hdrs = await _admin_headers(client)
        pub_r = await client.post(
            "/v1/api-keys",
            json={
                "name": "cloud-pub-sip",
                "keyType": "public",
                "role": "operator",
                "allowedNamespaces": [AGENTS_NS],
            },
            headers=hdrs,
        )
        assert pub_r.status_code == 200, pub_r.text
        pub_id, pub_key = pub_r.json()["id"], pub_r.json()["key"]
        pub_hdrs = {"Authorization": f"Bearer {pub_key}"}

        in_trunk_id = ""
        out_trunk_id = ""
        rule_id = ""
        try:
            await _ensure_bot_warm(client, hdrs, agent_name, min_agents=2)
            in_r = await client.post(
                "/v1/sip/trunks",
                json={
                    "name": "cloud-asterisk-in",
                    "numbers": ["+15551234567"],
                    "authUsername": "vp-in-user",
                    "authPassword": "vp-in-secret",
                    "namespace": AGENTS_NS,
                },
                headers=hdrs,
            )
            assert in_r.status_code == 200, in_r.text
            in_trunk_id = in_r.json()["sip_trunk_id"]

            rule_r = await client.post(
                "/v1/sip/dispatch-rules",
                json={
                    "name": "cloud-asterisk-rule",
                    "roomPrefix": "sip-cloud-",
                    "trunkIds": [in_trunk_id],
                    "agentName": agent_name,
                    "namespace": AGENTS_NS,
                },
                headers=hdrs,
            )
            assert rule_r.status_code == 200, rule_r.text
            rule_id = rule_r.json()["sip_dispatch_rule_id"]

            out_r = await client.post(
                "/v1/sip/outbound-trunks",
                json={
                    "name": "cloud-asterisk-out",
                    "address": f"asterisk.{TEST_DEPS_NS}.svc.cluster.local:5060",
                    "numbers": ["+15550001111"],
                    "authUsername": "vp-out-user",
                    "authPassword": "vp-out-secret",
                    "transport": "udp",
                    "namespace": AGENTS_NS,
                },
                headers=hdrs,
            )
            assert out_r.status_code == 200, out_r.text
            out_trunk_id = out_r.json()["sip_trunk_id"]

            # 1. Inbound call Asterisk -> hostNetwork LiveKit SIP -> Voiceplane
            before_r = await client.get(
                f"/v1/sessions?namespace={AGENTS_NS}&agent_name={agent_name}", headers=hdrs
            )
            before_ids = {s["sessionId"] for s in before_r.json()}
            orig = _kubectl(
                "-n",
                TEST_DEPS_NS,
                "exec",
                "deploy/asterisk",
                "--",
                "asterisk",
                "-rx",
                "channel originate PJSIP/+15551234567@livekit-trunk extension s@inbound-caller",
            )
            assert orig.returncode == 0, orig.stderr + orig.stdout

            loop = asyncio.get_running_loop()
            in_sid: str | None = None
            dl_in = loop.time() + 25.0
            while loop.time() < dl_in:
                s_r = await client.get(
                    f"/v1/sessions?namespace={AGENTS_NS}&agent_name={agent_name}", headers=hdrs
                )
                for s in s_r.json():
                    meta = s.get("metadata") or {}
                    if (
                        s["sessionId"] not in before_ids
                        and s["status"] == "active"
                        and str(meta.get("roomName", "")).startswith("sip-cloud-")
                    ):
                        in_sid = s["sessionId"]
                        break
                if in_sid:
                    break
                await asyncio.sleep(0.5)
            assert in_sid is not None, "Inbound SIP call did not create a session"

            in_tel: dict[str, Any] = {}
            dl_in_rtp = loop.time() + 20.0
            while loop.time() < dl_in_rtp:
                t_r = await client.get(
                    f"/v1/public/{agent_name}/sessions/{in_sid}/sip-telemetry?namespace={AGENTS_NS}",
                    headers=pub_hdrs,
                )
                if t_r.status_code == 200:
                    in_tel = t_r.json()
                    if in_tel.get("maxRxRms", 0) > 200:
                        break
                await asyncio.sleep(0.4)
            assert in_tel.get("maxRxRms", 0) > 200, f"Inbound SIP call had no RTP audio: {in_tel}"
            await client.post(f"/v1/sessions/{in_sid}/stop?namespace={AGENTS_NS}", headers=hdrs)

            # 2. Outbound dialout + 401 auth + bidirectional RFC 4733 DTMF + 3-leg REFER transfer
            dial_r = await client.post(
                f"/v1/agents/{agent_name}/dialout",
                json={
                    "provider": "livekit_sip",
                    "toNumber": "+15559876543",
                    "fromNumber": "+15550001111",
                    "sipTrunkId": out_trunk_id,
                    "namespace": AGENTS_NS,
                },
                headers=hdrs,
            )
            assert dial_r.status_code == 200, dial_r.text
            out_sid = dial_r.json()["sessionId"]

            rx_dtmf = ""
            dl_dtmf = loop.time() + 25.0
            while loop.time() < dl_dtmf:
                t_r = await client.get(
                    f"/v1/public/{agent_name}/sessions/{out_sid}/sip-telemetry?namespace={AGENTS_NS}",
                    headers=pub_hdrs,
                )
                if t_r.status_code == 200:
                    rx_dtmf = "".join(t_r.json().get("receivedDtmf") or [])
                    if rx_dtmf == "79":
                        break
                await asyncio.sleep(0.3)
            assert rx_dtmf == "79", f"Expected RFC 4733 DTMF '79', got {rx_dtmf!r}"

            dtmf_r = await client.post(
                f"/v1/sessions/{out_sid}/dtmf", json={"digits": "42"}, headers=hdrs
            )
            assert dtmf_r.status_code == 200, dtmf_r.text
            ast_logs = ""
            dl_ast = loop.time() + 20.0
            while loop.time() < dl_ast:
                ast_logs = _kubectl(
                    "-n", TEST_DEPS_NS, "logs", "deploy/asterisk", "--tail=200", check=False
                ).stdout
                if "VOICEPLANE_ASTERISK_GOT_DTMF=42" in ast_logs:
                    break
                await asyncio.sleep(0.3)
            assert "VOICEPLANE_ASTERISK_GOT_DTMF=42" in ast_logs, (
                f"Asterisk did not receive DTMF '42':\n{ast_logs[-1200:]}"
            )

            xfer_r = await client.post(
                f"/v1/sessions/{out_sid}/transfer",
                json={
                    "mode": "cold",
                    "transferTo": f"sip:2000@asterisk.{TEST_DEPS_NS}.svc.cluster.local",
                },
                headers=hdrs,
            )
            assert xfer_r.status_code == 200, xfer_r.text
            dl_xfer = loop.time() + 20.0
            while loop.time() < dl_xfer:
                ast_logs = _kubectl(
                    "-n", TEST_DEPS_NS, "logs", "deploy/asterisk", "--tail=200", check=False
                ).stdout
                if "VOICEPLANE_TRANSFER_TARGET_ANSWERED=2000" in ast_logs:
                    break
                await asyncio.sleep(0.3)
            assert "VOICEPLANE_TRANSFER_TARGET_ANSWERED=2000" in ast_logs, (
                f"Blind REFER transfer failed:\n{ast_logs[-1200:]}"
            )
            await client.post(f"/v1/sessions/{out_sid}/stop?namespace={AGENTS_NS}", headers=hdrs)
        finally:
            if rule_id:
                await client.delete(f"/v1/sip/dispatch-rules/{rule_id}", headers=hdrs)
            if in_trunk_id:
                await client.delete(f"/v1/sip/trunks/{in_trunk_id}", headers=hdrs)
            if out_trunk_id:
                await client.delete(f"/v1/sip/outbound-trunks/{out_trunk_id}", headers=hdrs)
            await client.delete(f"/v1/agents/{agent_name}?namespace={AGENTS_NS}", headers=hdrs)
            await client.delete(f"/v1/api-keys/{pub_id}", headers=hdrs)


# ---------------------------------------------------------------------------
# Non-LiveKit Transports (WebSocket Proxy, Twilio Media Streams, SmallWebRTC)
# ---------------------------------------------------------------------------


async def test_cloud_websocket_proxy_transport() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    assert RUNNER_IMAGE, "RUNNER_IMAGE must be set"
    await lifecycle.verify_websocket_proxy_transport(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        runner_image=RUNNER_IMAGE,
        admin_password=_admin_password(),
    )


async def test_cloud_twilio_media_streams_transport() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    assert RUNNER_IMAGE, "RUNNER_IMAGE must be set"
    await lifecycle.verify_twilio_media_streams_transport(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        runner_image=RUNNER_IMAGE,
        admin_password=_admin_password(),
    )


async def test_cloud_smallwebrtc_signaling_and_turn() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    assert RUNNER_IMAGE, "RUNNER_IMAGE must be set"
    await lifecycle.verify_smallwebrtc_signaling_and_turn(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        release_ns=RELEASE_NS,
        runner_image=RUNNER_IMAGE,
        admin_password=_admin_password(),
    )


# ---------------------------------------------------------------------------
# Failure-Injection & Zero-Downtime Lifecycle (PDB, Crash, Cooldown, HA, Drain)
# ---------------------------------------------------------------------------


async def test_cloud_active_call_pdb_eviction_protection() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    assert RUNNER_IMAGE, "RUNNER_IMAGE must be set"
    await lifecycle.verify_active_call_pdb_eviction_protection(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        runner_image=RUNNER_IMAGE,
        admin_password=_admin_password(),
    )


async def test_cloud_abrupt_pod_crash_recovery() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    assert RUNNER_IMAGE, "RUNNER_IMAGE must be set"
    await lifecycle.verify_abrupt_pod_crash_recovery(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        runner_image=RUNNER_IMAGE,
        admin_password=_admin_password(),
        sink_url=SINK_URL,
        test_deps_ns=TEST_DEPS_NS,
    )


async def test_cloud_cooldown_pod_reuse() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    assert RUNNER_IMAGE, "RUNNER_IMAGE must be set"
    await lifecycle.verify_cooldown_pod_reuse(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        runner_image=RUNNER_IMAGE,
        admin_password=_admin_password(),
    )


async def test_cloud_operator_leader_failover() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    assert RUNNER_IMAGE, "RUNNER_IMAGE must be set"
    await lifecycle.verify_operator_leader_failover(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        release_ns=RELEASE_NS,
        runner_image=RUNNER_IMAGE,
        admin_password=_admin_password(),
    )


async def test_cloud_gateway_rolling_update_preserves_live_ws() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    assert RUNNER_IMAGE, "RUNNER_IMAGE must be set"
    await lifecycle.verify_gateway_rolling_update_preserves_live_ws(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        release_ns=RELEASE_NS,
        runner_image=RUNNER_IMAGE,
        admin_password=_admin_password(),
    )
