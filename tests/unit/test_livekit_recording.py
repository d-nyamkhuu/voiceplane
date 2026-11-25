"""LiveKit recording: the Egress token's room-record grant and the session recording API."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import jwt
from voiceplane_gateway.k8s_client import K8sControlPlane
from voiceplane_gateway.transports.livekit import (
    LiveKitProvisioner,
    mint_livekit_egress_token,
)


def test_livekit_egress_token_has_room_record_grant() -> None:
    token = mint_livekit_egress_token("devkey", "secret-dev-livekit-key-at-least-32-chars")
    claims = jwt.decode(
        token,
        "secret-dev-livekit-key-at-least-32-chars",
        algorithms=["HS256"],
    )
    assert claims["iss"] == "devkey"
    assert claims["video"]["roomRecord"] is True


async def test_session_recording_start_and_stop_endpoints(
    gateway_app, asgi_client, login, store
) -> None:
    sessions = store
    settings: dict[str, Any] = dict(
        database_url=store.database_url,
        auth_mode="enforced",
        jwt_secret="tier3-jwt-secret-32-bytes-minimum-ok",
        local_auth_enabled=True,
        admin_email="admin@voiceplane.local",
        admin_password="Password123!",
        livekit_enabled=True,
        livekit_url="ws://localhost:7880",
        livekit_internal_url="ws://livekit.local:7880",
        livekit_api_key="devkey",
        livekit_api_secret="secret-dev-livekit-key-at-least-32-chars",
    )
    livekit = LiveKitProvisioner(
        client_url=settings["livekit_url"],
        internal_url=settings["livekit_internal_url"],
        api_key=settings["livekit_api_key"],
        api_secret=settings["livekit_api_secret"],
    )
    livekit.start_room_recording = AsyncMock(  # type: ignore[method-assign]
        return_value={"egress_id": "EG_12345", "status": "EGRESS_STARTING"}
    )
    livekit.stop_room_recording = AsyncMock(  # type: ignore[method-assign]
        return_value={"egress_id": "EG_12345", "status": "EGRESS_ENDING"}
    )

    app = gateway_app(k8s_client=K8sControlPlane(default_namespace="voiceplane-agents"), **settings)
    async with app.router.lifespan_context(app):
        app.state.ctx.livekit = livekit
        await sessions.create_session(
            session_id="sess-rec-1",
            agent_name="voice-bot",
            namespace="voiceplane-agents",
            pod_name="voice-bot-abc",
            revision="rev1",
            transport="livekit",
            metadata={"roomName": "voiceplane-voice-bot-1"},
        )

        async with asgi_client(app) as client:
            hdr = await login(client, "admin@voiceplane.local", "Password123!")

            rec_start = await client.post(
                "/v1/sessions/sess-rec-1/recording/start?audio_only=true",
                headers=hdr,
            )
            assert rec_start.status_code == 200
            assert rec_start.json()["egress_id"] == "EG_12345"

            rec_stop = await client.post(
                "/v1/sessions/sess-rec-1/recording/EG_12345/stop",
                headers=hdr,
            )
            assert rec_stop.status_code == 200
            assert rec_stop.json()["status"] == "EGRESS_ENDING"

            audits: list[dict[str, Any]] = (await client.get("/v1/audit-logs", headers=hdr)).json()
            actions = {a["action"] for a in audits}
            assert "session.recording_start" in actions
            assert "session.recording_stop" in actions
