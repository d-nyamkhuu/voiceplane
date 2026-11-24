"""Tier 3 enterprise tests: air-gap image mirroring, LiveKit Egress JWT, and recording API."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import fakeredis.aioredis
import httpx
import jwt
from pipecat_k8s_common.crd import PipecatAgentSpec
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_gateway.transports.livekit import (
    LiveKitProvisioner,
    mint_livekit_egress_token,
)
from pipecat_k8s_operator.pod_builder import build_agent_pod_manifest, rewrite_image_registry


def test_air_gapped_image_registry_rewriting() -> None:
    reg = "registry.internal.corp/pipecat-mirror"
    assert rewrite_image_registry("pipecat-k8s/agent:v1", reg) == (
        "registry.internal.corp/pipecat-mirror/pipecat-k8s/agent:v1"
    )
    assert rewrite_image_registry("ghcr.io/org/my-bot:2.0", reg) == (
        "registry.internal.corp/pipecat-mirror/org/my-bot:2.0"
    )
    assert rewrite_image_registry("redis:7-alpine", reg) == (
        "registry.internal.corp/pipecat-mirror/redis:7-alpine"
    )
    assert rewrite_image_registry("ghcr.io/org/my-bot:2.0", None) == "ghcr.io/org/my-bot:2.0"


def test_pod_builder_air_gap_registry_and_pull_secrets() -> None:
    spec = PipecatAgentSpec(
        image="ghcr.io/acme/voice-bot:1.0.0",
        imagePullSecrets=["agent-pull-secret"],
    )
    manifest = build_agent_pod_manifest(
        agent_name="voice-bot",
        namespace="pipecat-agents",
        revision="abcdef123456",
        spec=spec,
        default_image_registry="registry.internal.corp/mirror/",
        default_image_pull_secrets=["global-regcred", "agent-pull-secret"],
    )
    container = manifest["spec"]["containers"][0]
    assert container["image"] == "registry.internal.corp/mirror/acme/voice-bot:1.0.0"
    assert manifest["spec"]["imagePullSecrets"] == [
        {"name": "global-regcred"},
        {"name": "agent-pull-secret"},
    ]


def test_livekit_egress_token_has_room_record_grant() -> None:
    token = mint_livekit_egress_token("devkey", "secret-dev-livekit-key-at-least-32-chars")
    claims = jwt.decode(
        token,
        "secret-dev-livekit-key-at-least-32-chars",
        algorithms=["HS256"],
    )
    assert claims["iss"] == "devkey"
    assert claims["video"]["roomRecord"] is True


async def test_session_recording_start_and_stop_endpoints(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    db_path = tmp_path / "tier3.db"
    sessions = SessionStore(f"sqlite+aiosqlite:///{db_path}")

    settings = GatewaySettings(
        database_url=f"sqlite+aiosqlite:///{db_path}",
        auth_mode="enforced",
        jwt_secret="tier3-jwt-secret-32-bytes-minimum-ok",
        local_auth_enabled=True,
        admin_email="admin@pipecat.local",
        admin_password="Password123!",
        livekit_enabled=True,
        livekit_url="ws://localhost:7880",
        livekit_internal_url="ws://livekit.local:7880",
        livekit_api_key="devkey",
        livekit_api_secret="secret-dev-livekit-key-at-least-32-chars",
    )
    livekit = LiveKitProvisioner(
        client_url=settings.livekit_url,
        internal_url=settings.livekit_internal_url,
        api_key=settings.livekit_api_key,
        api_secret=settings.livekit_api_secret,
    )
    livekit.start_room_recording = AsyncMock(  # type: ignore[method-assign]
        return_value={"egress_id": "EG_12345", "status": "EGRESS_STARTING"}
    )
    livekit.stop_room_recording = AsyncMock(  # type: ignore[method-assign]
        return_value={"egress_id": "EG_12345", "status": "EGRESS_ENDING"}
    )

    app = create_gateway_app(
        settings=settings,
        redis_client=redis,
        k8s_client=K8sControlPlane(default_namespace="pipecat-agents"),
        session_store=sessions,
    )
    async with app.router.lifespan_context(app):
        app.state.ctx.livekit = livekit
        await sessions.create_session(
            session_id="sess-rec-1",
            agent_name="voice-bot",
            namespace="pipecat-agents",
            pod_name="voice-bot-abc",
            revision="rev1",
            transport="livekit",
            metadata={"roomName": "pipecat-voice-bot-1"},
        )

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            login = await client.post(
                "/auth/login",
                json={"email": "admin@pipecat.local", "password": "Password123!"},
            )
            assert login.status_code == 200
            hdr = {"Authorization": f"Bearer {login.cookies["__Host-pipecat_session"]}"}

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
