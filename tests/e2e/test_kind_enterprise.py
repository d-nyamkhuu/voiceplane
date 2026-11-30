"""Kubernetes `kind` Enterprise End-to-End Test Suite (zero Docker CLI calls).

Runs pure HTTP + ``kubectl`` verification against a live Voiceplane Helm release in ``kind``
(brought up by ``make kind-e2e-enterprise`` / ``deploy/kind/scripts/kind-e2e-enterprise.sh``)
with real Kubernetes Pods for:

- 2-replica Voiceplane Gateway on the bundled PostgreSQL + Operator + Nginx Dashboard + Valkey +
  LiveKit + LiveKit SIP + LiveKit Egress (installed via the real Helm chart and its dependencies)
- Dex OIDC, Keycloak 26 SAML 2.0, Asterisk PJSIP PBX, RustFS S3, and an in-cluster
  HMAC webhook sink (declarative K8s Pods in ``voiceplane-test-deps``)

Opt-in via ``VOICEPLANE_KIND_ENTERPRISE_E2E=1`` (or ``make kind-e2e-enterprise``).
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html
import os
import re
import subprocess
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(
        os.environ.get("VOICEPLANE_KIND_ENTERPRISE_E2E") != "1",
        reason="Run via `make kind-e2e-enterprise` (VOICEPLANE_KIND_ENTERPRISE_E2E=1)",
    ),
]

GATEWAY_URL = os.environ.get("GATEWAY_URL", "http://localhost:8000").rstrip("/")
DEX_URL = os.environ.get("DEX_URL", "http://127.0.0.1:15556/dex").rstrip("/")
S3_URL = os.environ.get("S3_URL", "http://127.0.0.1:19000").rstrip("/")
SINK_URL = os.environ.get("SINK_URL", "http://127.0.0.1:18081").rstrip("/")
S3_ACCESS = "rustfsadmin"
S3_SECRET = "rustfsadmin"
S3_BUCKET = "voiceplane-recordings"
AGENTS_NS = "voiceplane-agents"
TEST_DEPS_NS = "voiceplane-test-deps"

# Inline bot.py deployed onto real `voiceplane/runner-base:dev` K8s Pods via POST /v1/agents.
# Connects to the in-cluster LiveKit Service over WebRTC, publishes a live 440Hz PCM track,
# measures incoming RTP audio RMS, captures RFC 4733 SIP DTMF, injects outbound RFC 4733 DTMF
# when Voiceplane Gateway proxies POST /v1/sessions/{id}/dtmf -> /dtmf, and exposes /sip-telemetry
# through Voiceplane's per-session HTTP proxy.
_INLINE_SIP_E2E_BOT = '''"""In-cluster LiveKit SIP + Egress E2E verification bot."""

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
            await source.capture_frame(
                rtc.AudioFrame(
                    data=bytes(buf),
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
    return subprocess.run(
        ["kubectl", *args],
        capture_output=True,
        text=True,
        check=check,
    )


def _admin_password() -> str:
    res = _kubectl(
        "-n",
        "voiceplane-system",
        "get",
        "secret",
        "voiceplane-secrets",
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


def _sigv4_headers(
    *,
    method: str,
    host: str,
    path: str,
    query: str = "",
    payload: bytes = b"",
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
    canonical_headers = f"host:{host}\nx-amz-content-sha256:{payload_hash}\nx-amz-date:{amz_date}\n"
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
    scope = f"{date_stamp}/us-east-1/s3/aws4_request"
    string_to_sign = "\n".join(
        ["AWS4-HMAC-SHA256", amz_date, scope, hashlib.sha256(canonical_req.encode()).hexdigest()]
    )

    def _sign(key: bytes, msg: str) -> bytes:
        return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()

    k_signing = _sign(
        _sign(_sign(_sign(f"AWS4{S3_SECRET}".encode(), date_stamp), "us-east-1"), "s3"),
        "aws4_request",
    )
    sig = hmac.new(k_signing, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    return {
        "Host": host,
        "x-amz-date": amz_date,
        "x-amz-content-sha256": payload_hash,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={S3_ACCESS}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={sig}"
        ),
    }


async def _s3_req(
    client: httpx.AsyncClient, method: str, path: str, query: str = "", payload: bytes = b""
) -> httpx.Response:
    parsed = urllib.parse.urlparse(S3_URL)
    host = parsed.netloc
    hdrs = _sigv4_headers(method=method, host=host, path=path, query=query, payload=payload)
    url = f"{S3_URL}{path}" + (f"?{query}" if query else "")
    return await client.request(method, url, headers=hdrs, content=payload)


async def _ensure_enterprise_bot_warm(
    client: httpx.AsyncClient, hdrs: dict[str, str], agent_name: str, min_agents: int = 2
) -> None:
    runner_image = f"voiceplane/runner-base:{os.environ.get('IMAGE_TAG', 'dev')}"
    deploy = await client.post(
        "/v1/agents",
        json={
            "name": agent_name,
            "namespace": AGENTS_NS,
            "botCode": _INLINE_SIP_E2E_BOT,
            "spec": {
                "image": runner_image,
                "agentProfile": "agent-1x",
                "scaling": {"minAgents": min_agents, "maxAgents": max(4, min_agents + 1)},
                "transports": {"default": "livekit"},
            },
        },
        headers=hdrs,
    )
    assert deploy.status_code == 200, deploy.text

    loop = asyncio.get_running_loop()
    deadline = loop.time() + 120.0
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
    raise AssertionError(f"Agent '{agent_name}' never reached {min_agents} warm pods:\n{pods}")


# ---------------------------------------------------------------------------
# 1. Multi-Replica PostgreSQL + Durable Webhooks + Auth Config
# ---------------------------------------------------------------------------


async def test_kind_postgres_multireplica_durable_webhooks_and_analytics() -> None:
    # Verify 2 Ready Gateway Pods running against the bundled PostgreSQL
    jp = (
        "jsonpath={range .items[*]}{.metadata.name}:"
        "{.status.conditions[?(@.type=='Ready')].status}{'\\n'}{end}"
    )
    gw_pods = _kubectl(
        "-n",
        "voiceplane-system",
        "get",
        "pods",
        "-l",
        "app.kubernetes.io/component=gateway",
        "-o",
        jp,
    ).stdout.splitlines()
    ready_gw = [p for p in gw_pods if p.endswith(":True")]
    assert len(ready_gw) == 2, f"Expected 2 Ready Gateway pods on Postgres, got {gw_pods}"

    async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=25.0) as client:
        # Verify /auth/config exposes gatewayPublicUrl + both OIDC and SAML enabled
        cfg = (await client.get("/auth/config")).json()
        assert cfg["gatewayPublicUrl"] == GATEWAY_URL
        assert cfg["oauth2Enabled"] is True and cfg["oauth2ProviderName"] == "Dex"
        assert cfg["samlEnabled"] is True and cfg["samlProviderName"] == "Keycloak"

        hdrs = await _admin_headers(client)
        await client.delete(f"{SINK_URL}/events")

        # Register durable outbound webhook pointing to in-cluster webhook-sink Pod
        wh_r = await client.post(
            "/v1/webhooks",
            json={
                "name": "kind-durable-sink",
                "url": "http://webhook-sink.voiceplane-test-deps.svc.cluster.local:8080/events",
                "events": ["session.started", "session.completed"],
                "namespace": AGENTS_NS,
            },
            headers=hdrs,
        )
        assert wh_r.status_code == 200, wh_r.text
        wh_id = wh_r.json()["id"]
        wh_secret = wh_r.json()["secret"]

        pub_r = await client.post(
            "/v1/api-keys",
            json={
                "name": "kind-ent-pub-wh",
                "keyType": "public",
                "role": "operator",
                "allowedNamespaces": [AGENTS_NS],
            },
            headers=hdrs,
        )
        assert pub_r.status_code == 200, pub_r.text
        pub_id, pub_key = pub_r.json()["id"], pub_r.json()["key"]

        try:
            await _ensure_enterprise_bot_warm(client, hdrs, "ent-wh-bot", min_agents=1)
            start_r = await client.post(
                f"/v1/public/ent-wh-bot/start?namespace={AGENTS_NS}",
                json={"createLiveKitRoom": True},
                headers={"Authorization": f"Bearer {pub_key}"},
            )
            assert start_r.status_code == 200, start_r.text
            sid = start_r.json()["sessionId"]

            stop_r = await client.post(
                f"/v1/sessions/{sid}/stop?namespace={AGENTS_NS}", headers=hdrs
            )
            assert stop_r.status_code == 200, stop_r.text

            # Wait for durable DB webhook worker across the 2 Gateway replicas to deliver events
            loop = asyncio.get_running_loop()
            deadline = loop.time() + 15.0
            received: list[dict[str, Any]] = []
            while loop.time() < deadline:
                ev_r = await client.get(f"{SINK_URL}/events")
                received = [
                    e
                    for e in ev_r.json()
                    if isinstance(e.get("body"), dict)
                    and e["body"].get("data", {}).get("sessionId") == sid
                ]
                if len(received) >= 2:
                    break
                await asyncio.sleep(0.25)

            event_types = [e["body"]["event"] for e in received]
            assert event_types.count("session.started") == 1, f"Duplicate/missing start: {received}"
            assert event_types.count("session.completed") == 1, f"Duplicate/missing end: {received}"

            # Verify HMAC-SHA256 webhook signature on delivered payload
            for ev in received:
                ts = ev["headers"]["x-voiceplane-webhook-timestamp"]
                sig = ev["headers"]["x-voiceplane-webhook-signature"]
                expected = hmac.new(
                    wh_secret.encode("utf-8"),
                    ts.encode("ascii") + b"." + ev["raw"].encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                assert sig == f"sha256={expected}"

            # Verify Postgres session analytics endpoint succeeds
            an = await client.get(f"/v1/sessions/analytics?namespace={AGENTS_NS}", headers=hdrs)
            assert an.status_code == 200 and an.json()["totalSessions"] >= 1
        finally:
            await client.delete(f"/v1/agents/ent-wh-bot?namespace={AGENTS_NS}", headers=hdrs)
            await client.delete(f"/v1/webhooks/{wh_id}", headers=hdrs)
            await client.delete(f"/v1/api-keys/{pub_id}", headers=hdrs)


# ---------------------------------------------------------------------------
# 2. Dex OIDC PKCE Login (Nginx -> 2-Replica Gateway Pods -> Dex Pod)
# ---------------------------------------------------------------------------


async def test_kind_dex_oidc_pkce_login() -> None:
    async with httpx.AsyncClient(follow_redirects=False, timeout=20.0) as browser:
        r_login = await browser.get(f"{GATEWAY_URL}/auth/oauth2/login")
        assert r_login.status_code == 302, r_login.text
        dex_auth_url = r_login.headers["location"]
        assert dex_auth_url.startswith(f"{DEX_URL}/auth")
        assert "code_challenge=" in dex_auth_url

        cur = await browser.get(dex_auth_url, follow_redirects=True)
        assert cur.status_code == 200
        action, fields = _parse_html_form(cur.text)
        fields["login"] = "alice@acme.example"
        fields["password"] = "password"

        resp = await browser.post(
            urllib.parse.urljoin(str(cur.url), action), data=fields, follow_redirects=False
        )
        callback_url: str | None = None
        for _ in range(10):
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = urllib.parse.urljoin(str(resp.url), resp.headers["location"])
                if loc.startswith(f"{GATEWAY_URL}/auth/oauth2/callback"):
                    callback_url = loc
                    break
                resp = await browser.get(loc, follow_redirects=False)
            elif resp.status_code == 200 and "<form" in resp.text.lower():
                act2, f2 = _parse_html_form(resp.text)
                f2["approval"] = "approve"
                resp = await browser.post(
                    urllib.parse.urljoin(str(resp.url), act2),
                    data=f2,
                    follow_redirects=False,
                )
            else:
                raise AssertionError(f"Unexpected Dex step {resp.status_code}: {resp.text[:400]}")

        assert callback_url is not None, "Dex never redirected back to Voiceplane callback"
        r_cb = await browser.get(callback_url, follow_redirects=False)
        assert r_cb.status_code == 302, r_cb.text
        assert r_cb.headers["location"] == "/"

        me = await browser.get(f"{GATEWAY_URL}/auth/me")
        assert me.status_code == 200, me.text
        user = me.json()["user"]
        assert user["email"] == "alice@acme.example"
        assert user["authProvider"] == "oauth2"
        assert user["role"] == "system_admin"


# ---------------------------------------------------------------------------
# 3. Keycloak 26 SAML 2.0 Signed Login + Group Mapping + Replay Protection
# ---------------------------------------------------------------------------


async def test_kind_keycloak_saml2_signed_login_and_replay_protection() -> None:
    acs_url = f"{GATEWAY_URL}/auth/saml/acs"
    async with httpx.AsyncClient(follow_redirects=False, timeout=20.0) as browser:
        r_login = await browser.get(f"{GATEWAY_URL}/auth/saml/login?relay_state=/sessions")
        assert r_login.status_code == 302, r_login.text
        kc_redirect = r_login.headers["location"]
        assert "SAMLRequest=" in kc_redirect

        kc_page = await browser.get(kc_redirect, follow_redirects=True)
        assert kc_page.status_code == 200
        form_action, form_fields = _parse_html_form(kc_page.text)
        form_fields["username"] = "saml-alice"
        form_fields["password"] = "SamlPass123!"

        cookie_hdrs = [
            c.split(";", 1)[0]
            for step in [*kc_page.history, kc_page]
            for c in step.headers.get_list("set-cookie")
        ]
        kc_post = await browser.post(
            urllib.parse.urljoin(str(kc_page.url), form_action),
            data=form_fields,
            headers={"Cookie": "; ".join(cookie_hdrs)} if cookie_hdrs else {},
            follow_redirects=True,
        )
        assert kc_post.status_code == 200
        acs_action, acs_fields = _parse_html_form(kc_post.text)
        assert acs_action == acs_url
        assert "SAMLResponse" in acs_fields

        r_acs = await browser.post(acs_url, data=acs_fields, follow_redirects=False)
        assert r_acs.status_code == 302, f"ACS rejected Keycloak SAMLResponse: {r_acs.text}"
        assert r_acs.headers["location"] == "/sessions"

        me = await browser.get(f"{GATEWAY_URL}/auth/me")
        assert me.status_code == 200, me.text
        user = me.json()["user"]
        assert user["email"] == "saml-alice@acme.example"
        assert user["authProvider"] == "saml"
        assert user["role"] == "operator"
        assert user["allowedNamespaces"] == [AGENTS_NS]

        # Replaying the exact same Keycloak SAMLResponse must be rejected
        r_replay = await browser.post(acs_url, data=acs_fields, follow_redirects=False)
        assert r_replay.status_code in (400, 401), r_replay.text


# ---------------------------------------------------------------------------
# 4. Asterisk PBX + LiveKit SIP + Real Runner Pods (Digest Auth, RTP, DTMF, 3-Leg REFER)
# ---------------------------------------------------------------------------


async def test_kind_asterisk_pbx_livekit_sip_rtp_dtmf_and_transfer() -> None:
    agent_name = "ent-sip-bot"
    async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30.0) as client:
        hdrs = await _admin_headers(client)
        pub_r = await client.post(
            "/v1/api-keys",
            json={
                "name": "kind-ent-pub-sip",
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
            await _ensure_enterprise_bot_warm(client, hdrs, agent_name, min_agents=2)

            # 1. Provision Digest-Auth Inbound Trunk, Dispatch Rule, and Digest-Auth Outbound Trunk
            in_r = await client.post(
                "/v1/sip/trunks",
                json={
                    "name": "kind-asterisk-in",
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
                    "name": "kind-asterisk-rule",
                    "roomPrefix": "sip-kind-",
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
                    "name": "kind-asterisk-out",
                    "address": f"asterisk.{TEST_DEPS_NS}.svc.cluster.local:5060",
                    "numbers": ["+15550001111"],
                    "transport": "udp",
                    "authUsername": "vp-out-user",
                    "authPassword": "vp-out-secret",
                    "namespace": AGENTS_NS,
                },
                headers=hdrs,
            )
            assert out_r.status_code == 200, out_r.text
            out_trunk_id = out_r.json()["sip_trunk_id"]

            # 2. INBOUND CALL FROM ASTERISK POD (407 Digest Auth + 200 OK + Real RTP Audio!)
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
            deadline = loop.time() + 25.0
            while loop.time() < deadline:
                s_r = await client.get(
                    f"/v1/sessions?namespace={AGENTS_NS}&agent_name={agent_name}", headers=hdrs
                )
                for s in s_r.json():
                    meta = s.get("metadata") or {}
                    if s["status"] == "active" and str(meta.get("roomName", "")).startswith(
                        "sip-kind-"
                    ):
                        in_sid = s["sessionId"]
                        assert meta.get("fromNumber") == "+15559990000"
                        assert meta.get("toNumber") == "+15551234567"
                        assert meta.get("sipParticipantIdentity") == "sip_+15559990000"
                        break
                if in_sid:
                    break
                await asyncio.sleep(0.4)
            ast_tail = _kubectl(
                "-n", TEST_DEPS_NS, "logs", "deploy/asterisk", "--tail=80", check=False
            ).stdout
            assert in_sid is not None, (
                f"Inbound SIP call from Asterisk never created an active session.\n{ast_tail}"
            )

            # Query the real in-cluster Runner Pod through Voiceplane's per-session proxy!
            telem: dict[str, Any] = {}
            rms_deadline = loop.time() + 20.0
            while loop.time() < rms_deadline:
                t_r = await client.get(
                    f"/v1/public/{agent_name}/sessions/{in_sid}/sip-telemetry?namespace={AGENTS_NS}",
                    headers=pub_hdrs,
                )
                if t_r.status_code == 200:
                    telem = t_r.json()
                    if float(telem.get("maxRxRms", 0)) >= 500.0:
                        break
                await asyncio.sleep(0.3)
            assert float(telem.get("maxRxRms", 0)) >= 500.0, (
                f"Runner pod did not receive real Milliwatt RTP audio: {telem}"
            )
            ast_logs = _kubectl(
                "-n", TEST_DEPS_NS, "logs", "deploy/asterisk", "--tail=120", check=False
            ).stdout
            assert "VOICEPLANE_INBOUND_CALL_CONNECTED=1" in ast_logs
            await client.post(f"/v1/sessions/{in_sid}/stop?namespace={AGENTS_NS}", headers=hdrs)

            # 3. OUTBOUND DIALOUT TO ASTERISK POD (401 Digest Auth + Bidirectional RFC 4733 DTMF!)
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

            # 3a. Verify Caller -> Runner Pod real RFC 4733 DTMF ("7", "9")
            dtmf_deadline = loop.time() + 20.0
            rx_dtmf = ""
            while loop.time() < dtmf_deadline:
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

            # 3b. Verify Gateway -> Real Runner Pod -> LiveKit -> Asterisk RFC 4733 DTMF ("42")
            send_r = await client.post(
                f"/v1/sessions/{out_sid}/dtmf", json={"digits": "42"}, headers=hdrs
            )
            assert send_r.status_code == 200, send_r.text

            ast_dtmf_deadline = loop.time() + 20.0
            while loop.time() < ast_dtmf_deadline:
                ast_logs = _kubectl(
                    "-n", TEST_DEPS_NS, "logs", "deploy/asterisk", "--tail=120", check=False
                ).stdout
                if "VOICEPLANE_ASTERISK_GOT_DTMF=42" in ast_logs:
                    break
                await asyncio.sleep(0.3)
            assert "VOICEPLANE_ASTERISK_GOT_DTMF=42" in ast_logs, (
                f"Asterisk Read() did not capture DTMF '42':\n{ast_logs}"
            )

            # 4. FULL 3-LEG BLIND TRANSFER INSIDE ASTERISK POD (REFER -> extension 2000)
            xfer_r = await client.post(
                f"/v1/sessions/{out_sid}/transfer",
                json={
                    "mode": "cold",
                    "transferTo": f"sip:2000@asterisk.{TEST_DEPS_NS}.svc.cluster.local",
                },
                headers=hdrs,
            )
            assert xfer_r.status_code == 200, xfer_r.text

            xfer_deadline = loop.time() + 20.0
            while loop.time() < xfer_deadline:
                ast_logs = _kubectl(
                    "-n", TEST_DEPS_NS, "logs", "deploy/asterisk", "--tail=120", check=False
                ).stdout
                if "VOICEPLANE_TRANSFER_TARGET_ANSWERED=2000" in ast_logs:
                    break
                await asyncio.sleep(0.3)
            assert "VOICEPLANE_TRANSFER_TARGET_ANSWERED=2000" in ast_logs, (
                f"Asterisk transfer exten 2000 never answered:\n{ast_logs}"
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
# 5. LiveKit Egress Pod -> RustFS S3 Pod Call Recording (Real Helm Chart!)
# ---------------------------------------------------------------------------


async def test_kind_livekit_egress_s3_call_recording() -> None:
    agent_name = "ent-egress-bot"
    async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30.0) as client:
        hdrs = await _admin_headers(client)

        # Create S3 recordings bucket in RustFS Pod
        mk = await _s3_req(client, "PUT", f"/{S3_BUCKET}")
        assert mk.status_code in (200, 204, 409), (
            f"Create bucket failed: {mk.status_code} {mk.text}"
        )

        pub_r = await client.post(
            "/v1/api-keys",
            json={
                "name": "kind-ent-pub-egress",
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
            await _ensure_enterprise_bot_warm(client, hdrs, agent_name, min_agents=1)

            start_r = await client.post(
                f"/v1/public/{agent_name}/start?namespace={AGENTS_NS}",
                json={"createLiveKitRoom": True},
                headers=pub_hdrs,
            )
            assert start_r.status_code == 200, start_r.text
            sid = start_r.json()["sessionId"]

            # Wait for the real Runner Pod to connect to LiveKit and publish its 440Hz audio track
            loop = asyncio.get_running_loop()
            conn_deadline = loop.time() + 20.0
            while loop.time() < conn_deadline:
                t_r = await client.get(
                    f"/v1/public/{agent_name}/sessions/{sid}/sip-telemetry?namespace={AGENTS_NS}",
                    headers=pub_hdrs,
                )
                if t_r.status_code == 200 and t_r.json().get("connected"):
                    break
                await asyncio.sleep(0.3)

            # Trigger real LiveKit Egress recording via Voiceplane API
            rec_r = await client.post(
                f"/v1/sessions/{sid}/recording/start?audio_only=true", headers=hdrs
            )
            assert rec_r.status_code == 200, (
                f"Start recording failed ({rec_r.status_code}): {rec_r.text}\n"
                + _kubectl(
                    "-n",
                    "voiceplane-system",
                    "logs",
                    "deploy/voiceplane-livekit-egress",
                    "--tail=80",
                    check=False,
                ).stdout
            )
            egress_id = rec_r.json().get("egress_id")
            assert isinstance(egress_id, str) and egress_id.startswith("EG_")

            await asyncio.sleep(3.5)

            stop_rec = await client.post(
                f"/v1/sessions/{sid}/recording/{egress_id}/stop", headers=hdrs
            )
            assert stop_rec.status_code == 200, stop_rec.text
            await client.post(f"/v1/sessions/{sid}/stop?namespace={AGENTS_NS}", headers=hdrs)

            # Poll RustFS S3 Pod for the real uploaded Ogg Opus recording
            found_key: str | None = None
            up_deadline = loop.time() + 30.0
            while loop.time() < up_deadline:
                ls = await _s3_req(client, "GET", f"/{S3_BUCKET}", query="list-type=2")
                assert ls.status_code == 200, ls.text
                root = ET.fromstring(ls.text)
                keys = [
                    el.text
                    for el in root.iter()
                    if el.tag.endswith("Key")
                    and el.text
                    and sid in el.text
                    and el.text.endswith(".ogg")
                ]
                if keys:
                    found_key = keys[0]
                    break
                await asyncio.sleep(0.5)

            assert found_key is not None, (
                f"No .ogg recording for session {sid} found in S3 bucket '{S3_BUCKET}'.\n"
                + _kubectl(
                    "-n",
                    "voiceplane-system",
                    "logs",
                    "deploy/voiceplane-livekit-egress",
                    "--tail=80",
                    check=False,
                ).stdout
            )
            obj = await _s3_req(client, "GET", f"/{S3_BUCKET}/{found_key}")
            assert obj.status_code == 200
            assert len(obj.content) > 1000
            assert obj.content.startswith(b"OggS")
        finally:
            await client.delete(f"/v1/agents/{agent_name}?namespace={AGENTS_NS}", headers=hdrs)
            await client.delete(f"/v1/api-keys/{pub_id}", headers=hdrs)


# ---------------------------------------------------------------------------
# 6. Non-LiveKit Transports (WebSocket Proxy, Twilio Media Streams, SmallWebRTC)
# ---------------------------------------------------------------------------


def _kind_runner_image() -> str:
    return f"voiceplane/runner-base:{os.environ.get('IMAGE_TAG', 'dev')}"


async def test_kind_websocket_proxy_transport() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    await lifecycle.verify_websocket_proxy_transport(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        runner_image=_kind_runner_image(),
        admin_password=_admin_password(),
    )


async def test_kind_twilio_media_streams_transport() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    await lifecycle.verify_twilio_media_streams_transport(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        runner_image=_kind_runner_image(),
        admin_password=_admin_password(),
    )


async def test_kind_smallwebrtc_signaling_and_turn() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    await lifecycle.verify_smallwebrtc_signaling_and_turn(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        release_ns="voiceplane-system",
        runner_image=_kind_runner_image(),
        admin_password=_admin_password(),
    )


# ---------------------------------------------------------------------------
# 7. Failure-Injection & Zero-Downtime Lifecycle (PDB, Crash, Cooldown, HA, Drain)
# ---------------------------------------------------------------------------


async def test_kind_active_call_pdb_eviction_protection() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    await lifecycle.verify_active_call_pdb_eviction_protection(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        runner_image=_kind_runner_image(),
        admin_password=_admin_password(),
    )


async def test_kind_abrupt_pod_crash_recovery() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    await lifecycle.verify_abrupt_pod_crash_recovery(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        runner_image=_kind_runner_image(),
        admin_password=_admin_password(),
        sink_url=SINK_URL,
        test_deps_ns=TEST_DEPS_NS,
    )


async def test_kind_cooldown_pod_reuse() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    await lifecycle.verify_cooldown_pod_reuse(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        runner_image=_kind_runner_image(),
        admin_password=_admin_password(),
    )


async def test_kind_operator_leader_failover() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    await lifecycle.verify_operator_leader_failover(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        release_ns="voiceplane-system",
        runner_image=_kind_runner_image(),
        admin_password=_admin_password(),
    )


async def test_kind_gateway_rolling_update_preserves_live_ws() -> None:
    from e2e import cluster_lifecycle_helpers as lifecycle

    await lifecycle.verify_gateway_rolling_update_preserves_live_ws(
        gateway_url=GATEWAY_URL,
        agents_ns=AGENTS_NS,
        release_ns="voiceplane-system",
        runner_image=_kind_runner_image(),
        admin_password=_admin_password(),
    )


# ---------------------------------------------------------------------------
# 8. Warm-pool claims across Gateway replicas (docs/design/pool-state-in-kubernetes.md)
# ---------------------------------------------------------------------------


def _start_gateway_port_forwards() -> tuple[list[subprocess.Popen[bytes]], list[str]]:
    """One local port per Ready Gateway pod, so a test can address each replica directly.

    Waits for any Gateway rollout (an earlier test rolls it) to finish first: a port-forward
    to a replica that is about to be replaced would drop mid-request.
    """
    _kubectl(
        "-n",
        "voiceplane-system",
        "rollout",
        "status",
        "deployment/voiceplane-gateway",
        "--timeout=300s",
    )
    jp = (
        "jsonpath={range .items[*]}{.metadata.name}:{.metadata.deletionTimestamp}:"
        "{.status.conditions[?(@.type=='Ready')].status}{'\\n'}{end}"
    )
    rows = _kubectl(
        "-n",
        "voiceplane-system",
        "get",
        "pods",
        "-l",
        "app.kubernetes.io/component=gateway",
        "-o",
        jp,
    ).stdout.splitlines()
    # name:deletionTimestamp:Ready -- skip replicas already shutting down.
    names = sorted(r.split(":")[0] for r in rows if r.endswith("::True"))
    assert len(names) >= 2, f"Need 2 Ready Gateway replicas, got {rows}"
    procs: list[subprocess.Popen[bytes]] = []
    urls: list[str] = []
    for i, name in enumerate(names[:2]):
        port = 18600 + i
        procs.append(
            subprocess.Popen(
                [
                    "kubectl",
                    "-n",
                    "voiceplane-system",
                    "port-forward",
                    f"pod/{name}",
                    f"{port}:8000",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        )
        urls.append(f"http://127.0.0.1:{port}")
    return procs, urls


async def _wait_healthy(urls: list[str]) -> None:
    async with httpx.AsyncClient(timeout=3.0) as probe:
        for url in urls:
            for _ in range(30):
                try:
                    if (await probe.get(f"{url}/healthz")).status_code == 200:
                        break
                except httpx.HTTPError:
                    pass
                await asyncio.sleep(1.0)
            else:
                raise AssertionError(f"port-forward to {url} never answered")


async def test_kind_concurrent_claims_across_gateway_replicas() -> None:
    """Both replicas claim from the same pod labels: every session gets its own pod.

    Three concurrent starts (alternating replicas) against two warm pods: two win warm pods
    with the JSON Patch ``test`` on the state label, the third loses a race and waits for a
    cold pod. (Three, not more: a single-node kind cluster has CPU for only a few agent pods,
    and a start that waits for capacity outlives the others' calls.)
    Each session is then proxied through the *other* replica, which must find the pod by
    its session label (watch cache or the single-read fallback).
    """
    # Unique per run: a held call from an earlier run of the same agent still counts
    # against maxAgents until it ends.
    agent = f"e2e-claim-race-{os.urandom(3).hex()}"
    image = f"voiceplane/example-livekit-agent:{os.environ.get('IMAGE_TAG', 'dev')}"
    procs, urls = _start_gateway_port_forwards()
    try:
        await _wait_healthy(urls)
        async with httpx.AsyncClient(base_url=GATEWAY_URL, timeout=30.0) as client:
            hdrs = await _admin_headers(client)
            key_r = await client.post(
                "/v1/api-keys",
                json={
                    "name": "kind-claim-race-pub",
                    "keyType": "public",
                    "role": "operator",
                    "allowedNamespaces": [AGENTS_NS],
                },
                headers=hdrs,
            )
            assert key_r.status_code == 200, key_r.text
            key_id = key_r.json()["id"]
            pub = {"Authorization": f"Bearer {key_r.json()['key']}"}
            try:
                deploy = await client.post(
                    "/v1/agents",
                    json={
                        "name": agent,
                        "namespace": AGENTS_NS,
                        "spec": {
                            "image": image,
                            "agentProfile": "agent-1x",
                            "scaling": {
                                "minAgents": 2,
                                "maxAgents": 3,
                                "coldStartTimeoutSeconds": 150,
                            },
                            "transports": {"default": "livekit"},
                        },
                    },
                    headers=hdrs,
                )
                assert deploy.status_code == 200, deploy.text
                loop = asyncio.get_running_loop()
                deadline = loop.time() + 180.0
                while loop.time() < deadline:
                    warm = _kubectl(
                        "-n",
                        AGENTS_NS,
                        "get",
                        "pods",
                        "-l",
                        f"voiceplane.io/agent={agent},voiceplane.io/state=warm",
                        "-o",
                        "jsonpath={.items[*].metadata.name}",
                    ).stdout.split()
                    if len(warm) >= 2:
                        break
                    await asyncio.sleep(2.0)
                else:
                    raise AssertionError(f"{agent} never reached 2 warm pods")

                async def start(url: str) -> dict[str, Any]:
                    async with httpx.AsyncClient(base_url=url, timeout=170.0) as c:
                        r = await c.post(
                            f"/v1/public/{agent}/start?namespace={AGENTS_NS}",
                            json={"createLiveKitRoom": True, "body": {"holdSeconds": 120}},
                            headers=pub,
                        )
                    assert r.status_code == 200, f"{url}: {r.status_code} {r.text}"
                    return {**r.json(), "via": url}

                started = await asyncio.gather(*(start(urls[i % 2]) for i in range(3)))
                pods = [s["podName"] for s in started]
                assert len(set(pods)) == 3, f"Two sessions share a pod: {started}"
                for s in started:
                    label = _kubectl(
                        "-n",
                        AGENTS_NS,
                        "get",
                        "pod",
                        s["podName"],
                        "-o",
                        "jsonpath={.metadata.labels['voiceplane\\.io/session-id']}",
                    ).stdout.strip()
                    assert label == s["sessionId"], f"{s['podName']} carries session {label!r}"

                for s in started:
                    other = urls[1] if s["via"] == urls[0] else urls[0]
                    async with httpx.AsyncClient(base_url=other, timeout=15.0) as c:
                        ping = await c.get(
                            f"/v1/public/{agent}/sessions/{s['sessionId']}/ping"
                            f"?namespace={AGENTS_NS}",
                            headers=pub,
                        )
                    assert ping.status_code == 200, f"proxy via {other}: {ping.text}"
                    assert ping.json().get("pong") is True

                for s in started:
                    await client.post(
                        f"/v1/sessions/{s['sessionId']}/stop?namespace={AGENTS_NS}", headers=hdrs
                    )
            finally:
                await client.delete(f"/v1/agents/{agent}?namespace={AGENTS_NS}", headers=hdrs)
                await client.delete(f"/v1/api-keys/{key_id}", headers=hdrs)
    finally:
        for p in procs:
            p.terminate()
