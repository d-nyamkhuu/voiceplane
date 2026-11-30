"""Integration tests for P0/P1 fixes and Tier 1 voice-agent features."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import math
import struct
import time
from typing import Any
from unittest.mock import AsyncMock

import httpx
import jwt
from voiceplane_common.auth import (
    callback_token_key,
    mint_callback_token,
    runner_callback_key,
    sign_internal_request,
)
from voiceplane_common.constants import PodState, TransportType
from voiceplane_common.crd import (
    ObservabilitySpec,
    SipTransportSpec,
    TransportsSpec,
    VoiceAgentSpec,
)
from voiceplane_common.models import ActivatePodRequest
from voiceplane_runner.dev import create_dev_runner_app
from voiceplane_runner.recording import SessionAudioRecorder
from voiceplane_runner.server import AgentRunner, create_runner_app


def _make_sine_pcm16(sample_rate: int = 8000, duration_ms: int = 200) -> bytes:
    n = int(sample_rate * duration_ms / 1000)
    samples = [int(8000 * math.sin(2 * math.pi * 440.0 * i / sample_rate)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


async def test_session_recording_upload_playback_range_and_viewer_rbac(
    gateway_app, asgi_client, login, register_warm_pod
) -> None:
    master_secret = "rec-internal-master-secret-32-chars-minimum!!"
    app = gateway_app(
        auth_mode="enforced",
        jwt_secret="rec-jwt-secret-32-chars-minimum-ok!!",
        session_token_secret="rec-sess-secret-32-chars-minimum-ok!",
        internal_auth_secret=master_secret,
        admin_email="admin@voiceplane.local",
        admin_password="StrongAdminPassword123!",
    )
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        admin_hdrs = await login(client, "admin@voiceplane.local", "StrongAdminPassword123!")
        ctx = app.state.ctx

        spec = VoiceAgentSpec(
            image="ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.2.0",
            observability=ObservabilitySpec(autoRecord=True),
        )
        dep = await client.post(
            "/v1/agents",
            json={"name": "rec-bot", "spec": spec.model_dump(mode="json")},
            headers=admin_hdrs,
        )
        assert dep.status_code == 200
        rev = dep.json()["revision"]

        pod_name = "rec-bot-pod-1"
        await register_warm_pod(
            "voiceplane-agents", "rec-bot", rev, pod_name, pod_ip="10.0.0.9", current=True
        )
        session_id = "sess-rec-001"
        await ctx.sessions.create_session(
            session_id=session_id,
            agent_name="rec-bot",
            namespace="voiceplane-agents",
            pod_name=pod_name,
            revision=rev,
            transport="websocket",
            metadata={"autoRecord": True},
        )

        # Generate valid 16kHz RIFF WAV from 8kHz & 24kHz PCM via SessionAudioRecorder
        recorder = SessionAudioRecorder()
        recorder.append_frame(_make_sine_pcm16(8000, 150), sample_rate=8000, track="user")
        recorder.append_frame(_make_sine_pcm16(24000, 150), sample_rate=24000, track="bot")
        wav_bytes = recorder.to_wav_bytes()
        assert wav_bytes[:4] == b"RIFF" and wav_bytes[8:12] == b"WAVE"

        cb_token = mint_callback_token(
            secret=callback_token_key(master_secret),
            session_id=session_id,
            pod_name=pod_name,
            ttl_seconds=600,
        )
        pod_cb_key = runner_callback_key(master_secret, "voiceplane-agents", pod_name)
        path = f"/internal/sessions/{session_id}/recording"
        sig_headers = sign_internal_request(pod_cb_key, wav_bytes, method="POST", path=path)
        up = await client.post(
            f"{path}?duration_ms=300",
            content=wav_bytes,
            headers={
                "Content-Type": "audio/wav",
                "X-Voiceplane-Callback-Token": cb_token,
                **sig_headers,
            },
        )
        assert up.status_code == 200
        assert up.json()["stored"] is True

        # Operator/Admin can inspect metadata and stream full + HTTP 206 byte-range audio
        info = await client.get(f"/v1/sessions/{session_id}/recording", headers=admin_hdrs)
        assert info.status_code == 200
        assert info.json()["available"] is True
        assert info.json()["sizeBytes"] == len(wav_bytes)

        full_audio = await client.get(
            f"/v1/sessions/{session_id}/recording/audio", headers=admin_hdrs
        )
        assert full_audio.status_code == 200
        assert full_audio.content == wav_bytes

        partial = await client.get(
            f"/v1/sessions/{session_id}/recording/audio",
            headers={**admin_hdrs, "Range": "bytes=0-43"},
        )
        assert partial.status_code == 206
        assert len(partial.content) == 44
        assert partial.content[:4] == b"RIFF"

        # Viewer role can see recording metadata shape, but raw call audio returns 403
        await client.post(
            "/v1/admin/users",
            json={
                "email": "viewer@voiceplane.local",
                "name": "Viewer",
                "password": "ViewerPassword123!",
                "role": "viewer",
                "allowedNamespaces": ["voiceplane-agents"],
            },
            headers=admin_hdrs,
        )
        viewer_hdrs = await login(client, "viewer@voiceplane.local", "ViewerPassword123!")
        denied = await client.get(f"/v1/sessions/{session_id}/recording/audio", headers=viewer_hdrs)
        assert denied.status_code == 403


async def test_secret_rotation_rolls_referencing_agents_and_manual_restart(
    gateway_app, asgi_client, login
) -> None:
    app = gateway_app(
        auth_mode="enforced",
        jwt_secret="rot-jwt-secret-32-chars-minimum-ok!!",
        session_token_secret="rot-sess-secret-32-chars-minimum-ok!",
        internal_auth_secret="rot-internal-secret-32-chars-min-ok!",
        admin_email="admin@voiceplane.local",
        admin_password="StrongAdminPassword123!",
    )
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        admin_hdrs = await login(client, "admin@voiceplane.local", "StrongAdminPassword123!")

        await client.post(
            "/v1/secrets",
            json={"name": "ai-keys", "data": {"OPENAI_API_KEY": "sk-old-111"}},
            headers=admin_hdrs,
        )
        dep = await client.post(
            "/v1/agents",
            json={
                "name": "voice-assistant",
                "spec": {
                    "image": "ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.2.0",
                    "secretRefs": ["ai-keys"],
                },
            },
            headers=admin_hdrs,
        )
        assert dep.status_code == 200
        rev_initial = dep.json()["revision"]

        # Rotating secret automatically updates secretDigests, changes revision, & logs history
        rot = await client.post(
            "/v1/secrets",
            json={"name": "ai-keys", "data": {"OPENAI_API_KEY": "sk-new-222"}},
            headers=admin_hdrs,
        )
        assert rot.status_code == 200

        after_rot = await client.get("/v1/agents/voice-assistant", headers=admin_hdrs)
        rev_rotated = after_rot.json()["revision"]
        assert rev_rotated != rev_initial
        assert "ai-keys" in after_rot.json()["spec"]["secretDigests"]

        # Manual rolling restart rotates rolloutNonce & revision cleanly
        restarted = await client.post("/v1/agents/voice-assistant/restart", headers=admin_hdrs)
        assert restarted.status_code == 200
        assert restarted.json()["revision"] != rev_rotated

        revs = await client.get("/v1/agents/voice-assistant/revisions", headers=admin_hdrs)
        assert revs.status_code == 200
        assert len(revs.json()) >= 3


async def test_livekit_sip_inbound_webhook_dispatches_warm_pod_idempotently(
    gateway_app, asgi_client, register_warm_pod, monkeypatch
) -> None:
    lk_key = "lk-sip-key-123456"
    lk_secret = "lk-sip-secret-32-chars-minimum-ok!!"
    app = gateway_app(
        auth_mode="enforced",
        jwt_secret="sip-jwt-secret-32-chars-minimum-ok!!",
        session_token_secret="sip-sess-secret-32-chars-minimum-ok!",
        internal_auth_secret="sip-internal-secret-32-chars-min-ok!",
        livekit_enabled=True,
        livekit_api_key=lk_key,
        livekit_api_secret=lk_secret,
        admin_email="admin@voiceplane.local",
        admin_password="StrongAdminPassword123!",
    )
    activated: list[ActivatePodRequest] = []

    async def fake_activate(_ctx: Any, _claimed: Any, req: ActivatePodRequest) -> None:
        activated.append(req)

    monkeypatch.setattr("voiceplane_gateway.routes.public._activate_claimed_pod", fake_activate)

    async with app.router.lifespan_context(app), asgi_client(app) as client:
        ctx = app.state.ctx
        spec = VoiceAgentSpec(image="ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.2.0")
        agent_resp = await ctx.k8s.upsert_agent("inbound-sip-bot", spec, "voiceplane-agents")
        await register_warm_pod(
            "voiceplane-agents",
            "inbound-sip-bot",
            agent_resp.revision,
            "inbound-sip-pod-1",
            pod_ip="10.244.1.10",
            current=True,
        )

        event_payload = {
            "event": "participant_joined",
            "room": {
                "sid": "RM_123",
                "name": "sip-caller-5551234",
                "metadata": json.dumps(
                    {"agentName": "inbound-sip-bot", "namespace": "voiceplane-agents"}
                ),
            },
            "participant": {
                "sid": "PA_SIP_1",
                "identity": "sip_+15551234567",
                "kind": "SIP",
                "attributes": {
                    "sip.callID": "call-abc",
                    "sip.phoneNumber": "+15551234567",
                    "sip.trunkPhoneNumber": "+18005550199",
                },
            },
        }
        raw_body = json.dumps(event_payload).encode("utf-8")
        sha_b64 = base64.b64encode(hashlib.sha256(raw_body).digest()).decode("ascii")
        now = int(time.time())
        lk_jwt = jwt.encode(
            {"iss": lk_key, "nbf": now - 5, "exp": now + 60, "sha256": sha_b64},
            lk_secret,
            algorithm="HS256",
        )

        res1 = await client.post(
            "/internal/livekit/webhook",
            content=raw_body,
            headers={"Authorization": lk_jwt, "Content-Type": "application/json"},
        )
        assert res1.status_code == 200
        body1 = res1.json()
        assert body1["dispatched"] is True
        assert body1["podName"] == "inbound-sip-pod-1"
        assert len(activated) == 1
        assert activated[0].roomName == "sip-caller-5551234"
        assert activated[0].callData["from_number"] == "+15551234567"

        # Duplicate webhook delivery for the same SIP room is idempotently ignored
        res2 = await client.post(
            "/internal/livekit/webhook",
            content=raw_body,
            headers={"Authorization": lk_jwt, "Content-Type": "application/json"},
        )
        assert res2.status_code == 200
        assert res2.json()["dispatched"] is False
        assert res2.json()["reason"] == "already_dispatched"


async def test_twilio_http_webhook_signature_dialout_and_webhook_retry(
    gateway_app, asgi_client, login, register_warm_pod, monkeypatch
) -> None:
    twilio_token = "twilio-auth-token-secret-12345"
    app = gateway_app(
        auth_mode="enforced",
        jwt_secret="tw-jwt-secret-32-chars-minimum-ok!!",
        session_token_secret="tw-sess-secret-32-chars-minimum-ok!",
        internal_auth_secret="tw-internal-secret-32-chars-min-ok!",
        gateway_public_url="https://voice.acme.example",
        twilio_auth_token=twilio_token,
        admin_email="admin@voiceplane.local",
        admin_password="StrongAdminPassword123!",
        # The test drives process_due_webhook_deliveries itself; the background worker would
        # race it for the retried row.
        webhook_worker_enabled=False,
    )
    monkeypatch.setattr(
        "voiceplane_gateway.routes.public._activate_claimed_pod",
        AsyncMock(return_value=None),
    )

    async with app.router.lifespan_context(app), asgi_client(app) as client:
        admin_hdrs = await login(client, "admin@voiceplane.local", "StrongAdminPassword123!")
        ctx = app.state.ctx

        spec = VoiceAgentSpec(
            image="ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.2.0",
            transports=TransportsSpec(sip=SipTransportSpec(enabled=True, domain="sip.acme.test")),
        )
        dep = await client.post(
            "/v1/agents",
            json={"name": "dial-bot", "spec": spec.model_dump(mode="json")},
            headers=admin_hdrs,
        )
        assert dep.status_code == 200
        rev = dep.json()["revision"]

        # 1. Inbound Twilio HTTP webhook succeeds with X-Twilio-Signature (no Bearer or ?token=)
        path = "/v1/public/webhooks/voiceplane-agents/dial-bot/twilio"
        full_url = f"https://voice.acme.example{path}"
        form_params = {"CallSid": "CA999", "From": "+15550001111", "To": "+15550002222"}
        sig_payload = full_url + "".join(f"{k}{form_params[k]}" for k in sorted(form_params))
        tw_sig = base64.b64encode(
            hmac.new(twilio_token.encode(), sig_payload.encode(), hashlib.sha1).digest()
        ).decode("ascii")

        wh_res = await client.post(
            path,
            data=form_params,
            headers={"X-Twilio-Signature": tw_sig},
        )
        assert wh_res.status_code == 200
        assert "<Connect><Stream" in wh_res.text

        # 2. Outbound Direct SIP dialout claims pod and starts outbound call
        await register_warm_pod(
            "voiceplane-agents", "dial-bot", rev, "dial-pod-1", pod_ip="10.0.0.5", current=True
        )
        dial_res = await client.post(
            "/v1/agents/dial-bot/dialout",
            json={"toNumber": "+15558889999", "provider": "sip"},
            headers=admin_hdrs,
        )
        assert dial_res.status_code == 200
        assert dial_res.json()["status"] == "dialing"
        assert dial_res.json()["sessionId"]

        # 3. Failed outbound webhook delivery can be manually retried
        wh_create = await client.post(
            "/v1/webhooks",
            json={
                "name": "crm-sync",
                "url": "https://crm.example.com/voiceplane-hook",
                "namespace": "voiceplane-agents",
            },
            headers=admin_hdrs,
        )
        assert wh_create.status_code == 200
        wh_id = wh_create.json()["id"]
        await ctx.sessions.record_webhook_delivery(
            webhook_id=wh_id,
            event_type="session.completed",
            status_code=503,
            success=False,
            error="HTTP 503",
            attempts=3,
            payload_json=json.dumps({"sessionId": "s-1", "status": "completed"}),
        )
        deliveries = await client.get(f"/v1/webhooks/{wh_id}/deliveries", headers=admin_hdrs)
        delivery_id = deliveries.json()[0]["id"]

        async def fake_post(*_args: Any, **_kwargs: Any) -> tuple[bool, int, str | None, bool]:
            return True, 200, None, False

        monkeypatch.setattr("voiceplane_gateway.webhooks.attempt_webhook_post", fake_post)
        # Manual retry re-queues the row for the worker instead of POSTing itself.
        retried = await client.post(
            f"/v1/webhooks/{wh_id}/deliveries/{delivery_id}/retry", headers=admin_hdrs
        )
        assert retried.status_code == 200
        assert retried.json()["success"] is False
        assert retried.json()["attempts"] == 3
        from voiceplane_gateway.webhooks import process_due_webhook_deliveries

        await process_due_webhook_deliveries(ctx)
        after = await client.get(f"/v1/webhooks/{wh_id}/deliveries", headers=admin_hdrs)
        row = next(d for d in after.json() if d["id"] == delivery_id)
        assert row["success"] is True
        assert row["attempts"] == 4
        again = await client.post(
            f"/v1/webhooks/{wh_id}/deliveries/{delivery_id}/retry", headers=admin_hdrs
        )
        assert again.status_code == 409


async def test_runner_connect_timeout_dtmf_and_local_dev_server(monkeypatch) -> None:
    # 1. Abandoned WebSocket /activate times out cleanly and returns runner to WARM/TERMINATED
    monkeypatch.setenv("VOICEPLANE_CONNECT_TIMEOUT_SECONDS", "0.15")
    completed_events: list[tuple[str, str | None]] = []

    async def noop_bot(args: Any) -> None:
        await args.cancel_event.wait()

    runner = AgentRunner(bot_fn=noop_bot, auto_exit_on_complete=False)

    async def capture_complete(
        req: ActivatePodRequest, status: str, reason: str | None, metrics: Any = None
    ) -> None:
        completed_events.append((status, reason))

    monkeypatch.setattr(runner, "_notify_gateway_complete", capture_complete)
    await runner.run_prewarm()
    await runner.activate(
        ActivatePodRequest(
            sessionId="abandoned-ws-1",
            agentName="ws-bot",
            transport=TransportType.WEBSOCKET,
            idleTimeoutSeconds=10,
        )
    )
    assert runner.state == PodState.ACTIVE
    await asyncio.sleep(0.3)
    assert runner.state == PodState.TERMINATED
    assert completed_events and completed_events[0][0] == "timeout"

    # 2. Local --dev runner app serves /dev HTML, /dev/start, /dev/timeline, and /dev/stop
    dev_runner = AgentRunner(bot_fn=noop_bot, auto_exit_on_complete=False, dev_mode=True)
    dev_app = create_dev_runner_app(dev_runner)
    async with (
        dev_app.router.lifespan_context(dev_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=dev_app), base_url="http://127.0.0.1:8080"
        ) as dev_client,
    ):
        page = await dev_client.get("/dev")
        assert page.status_code == 200
        assert "Voiceplane Local Voice Playground" in page.text

        started = await dev_client.post("/dev/start", json={"transport": "websocket"})
        assert started.status_code == 200
        assert started.json()["transport"] == "websocket"

        tl = await dev_client.get("/dev/timeline")
        assert tl.status_code == 200
        assert tl.json()["state"] == "active"

        stopped = await dev_client.post("/dev/stop")
        assert stopped.status_code == 200
        assert stopped.json()["stopped"] is True

    # 3. Signed POST /dtmf dispatches digits onto active session
    cmd_key = "runner-cmd-hmac-key-32-chars-minimum"
    monkeypatch.setenv("VOICEPLANE_RUNNER_COMMAND_KEY", cmd_key)
    monkeypatch.setenv("VOICEPLANE_CONNECT_TIMEOUT_SECONDS", "30")
    received_digits: list[str] = []

    async def dtmf_bot(args: Any) -> None:
        args.register_dtmf_handler(lambda d: received_digits.append(d))
        await args.cancel_event.wait()

    prod_runner = AgentRunner(bot_fn=dtmf_bot, auto_exit_on_complete=False)
    prod_app = create_runner_app(prod_runner)
    async with (
        prod_app.router.lifespan_context(prod_app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=prod_app), base_url="http://10.0.0.2:8080"
        ) as r_client,
    ):
        act_body = (
            ActivatePodRequest(
                sessionId="dtmf-sess-1",
                agentName="ivr-bot",
                transport=TransportType.LIVEKIT,
                livekitUrl="ws://localhost:7880",
                livekitToken="tok",
                roomName="rm-1",
            )
            .model_dump_json()
            .encode()
        )
        await r_client.post(
            "/activate",
            content=act_body,
            headers={
                "Content-Type": "application/json",
                **sign_internal_request(cmd_key, act_body, method="POST", path="/activate"),
            },
        )
        await asyncio.sleep(0.05)

        dtmf_raw = json.dumps({"digits": "42#"}).encode()
        dtmf_res = await r_client.post(
            "/dtmf",
            content=dtmf_raw,
            headers={
                "Content-Type": "application/json",
                **sign_internal_request(cmd_key, dtmf_raw, method="POST", path="/dtmf"),
            },
        )
        assert dtmf_res.status_code == 200
        assert received_digits == ["42#"]
        await prod_runner.stop_active_session()
