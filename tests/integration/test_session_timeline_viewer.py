"""End-to-end tests for the Call Session Viewer:
- Runner SessionTimelineObserver capturing Pipecat frames (turns, transcripts, tool calls,
  barge-ins, latencies, errors, deduplication, and PII/payload redaction).
- Authenticated Runner -> Gateway POST /internal/sessions/{id}/events ingestion (HMAC + token).
- RBAC-scoped GET /v1/sessions/{id}/timeline with turn latency rollups and tool call summaries.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import fakeredis.aioredis
import httpx
import pytest
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    ErrorFrame,
    FunctionCallInProgressFrame,
    FunctionCallResultFrame,
    InterruptionFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMTextFrame,
    MetricsFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
)
from pipecat.metrics.metrics import (
    LLMTokenUsage,
    LLMUsageMetricsData,
    TTFBMetricsData,
    TTSUsageMetricsData,
)
from pipecat.observers.base_observer import FramePushed
from pipecat.processors.frame_processor import FrameDirection
from pipecat_k8s_common.auth import (
    mint_callback_token,
    runner_callback_key,
    sign_internal_request,
)
from pipecat_k8s_common.models import SessionEventsBatchRequest
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_gateway.session_lifecycle import callback_token_secret
from pipecat_k8s_runner.timeline import SessionTimelineCollector, SessionTimelineObserver


@dataclass
class _StubProcessor:
    name: str


def _push(frame: Any, source_name: str = "OpenAILLMService", *, first_push: bool = True):
    return FramePushed(
        source=_StubProcessor(name=source_name),  # type: ignore[arg-type]
        destination=_StubProcessor(name="Downstream"),  # type: ignore[arg-type]
        frame=frame,
        direction=FrameDirection.DOWNSTREAM,
        timestamp=0,
        first_push=first_push,
    )


@pytest.mark.asyncio
async def test_session_timeline_observer_captures_turns_tools_metrics_and_redaction() -> None:
    # The agent opted into content capture (spec.observability.captureTranscripts/ToolPayloads).
    collector = SessionTimelineCollector(
        session_id="sess-obs-1",
        pod_name="bot-pod-1",
        capture_transcripts=True,
        capture_tool_payloads=True,
    )
    observer = SessionTimelineObserver(collector)

    # Turn 1: User speaks -> Transcript -> Tool call -> LLM response -> Bot speaks -> Barge-in
    await observer.on_push_frame(_push(UserStartedSpeakingFrame(), "VAD"))
    await observer.on_push_frame(_push(UserStoppedSpeakingFrame(), "VAD"))
    tf = TranscriptionFrame(text="What is the status of order 4821?", user_id="u1", timestamp="0")
    await observer.on_push_frame(_push(tf, "DeepgramSTTService", first_push=True))
    # Duplicate relay push with first_push=False must be ignored
    await observer.on_push_frame(_push(tf, "ContextAgg", first_push=False))

    await observer.on_push_frame(
        _push(
            FunctionCallInProgressFrame(
                function_name="lookup_order",
                tool_call_id="call_abc",
                arguments={"order_id": "4821"},
            ),
            "OpenAILLMService",
        )
    )
    await observer.on_push_frame(
        _push(
            FunctionCallResultFrame(
                function_name="lookup_order",
                tool_call_id="call_abc",
                arguments={"order_id": "4821"},
                result={"status": "shipped", "eta": "tomorrow"},
            ),
            "OpenAILLMService",
        )
    )

    await observer.on_push_frame(_push(LLMFullResponseStartFrame(), "OpenAILLMService"))
    await observer.on_push_frame(_push(LLMTextFrame(text="Your order 4821 "), "OpenAILLMService"))
    await observer.on_push_frame(_push(LLMTextFrame(text="arrives tomorrow."), "OpenAILLMService"))
    await observer.on_push_frame(_push(LLMFullResponseEndFrame(), "OpenAILLMService"))

    await observer.on_push_frame(
        _push(
            MetricsFrame(
                data=[
                    TTFBMetricsData(processor="OpenAILLMService", value=0.215),
                    TTFBMetricsData(processor="CartesiaTTSService", value=0.145),
                    LLMUsageMetricsData(
                        processor="OpenAILLMService",
                        value=LLMTokenUsage(
                            prompt_tokens=120, completion_tokens=34, total_tokens=154
                        ),
                    ),
                    TTSUsageMetricsData(processor="CartesiaTTSService", value=34),
                ]
            ),
            "OpenAILLMService",
        )
    )
    await observer.on_push_frame(_push(BotStartedSpeakingFrame(), "CartesiaTTSService"))
    await observer.on_push_frame(_push(InterruptionFrame(), "VAD"))
    await observer.on_push_frame(_push(BotStoppedSpeakingFrame(), "CartesiaTTSService"))
    await observer.on_push_frame(_push(ErrorFrame(error="TTS hiccup", fatal=False), "TTS"))

    evs = collector.recorded_events
    types = [e.eventType for e in evs]
    assert types.count("user.transcript") == 1
    assert "tool.started" in types
    assert "tool.completed" in types
    assert "llm.response" in types
    assert "user.interruption" in types
    assert "pipeline.error" in types

    llm_ev = next(e for e in evs if e.eventType == "llm.response")
    assert llm_ev.text == "Your order 4821 arrives tomorrow."

    tool_ev = next(e for e in evs if e.eventType == "tool.completed")
    assert tool_ev.payload["toolName"] == "lookup_order"
    assert tool_ev.payload["arguments"] == {"order_id": "4821"}
    assert tool_ev.payload["result"] == {"status": "shipped", "eta": "tomorrow"}

    metrics = collector.summary_metrics()
    assert metrics["ttfbMs"] == 215.0
    assert metrics["ttfaMs"] == 145.0
    assert metrics["llmTokens"] == 154
    assert metrics["ttsChars"] == 34

    # Privacy redaction mode hides transcripts and tool payloads
    redacted_collector = SessionTimelineCollector(session_id="sess-obs-2", pod_name="bot-pod-2")
    # Without an opt-in on the collector the observer redacts by default (C1).
    redacted_obs = SessionTimelineObserver(redacted_collector)
    await redacted_obs.on_push_frame(
        _push(TranscriptionFrame(text="My SSN is 123-45-6789", user_id="u1", timestamp="0"))
    )
    await redacted_obs.on_push_frame(
        _push(
            FunctionCallResultFrame(
                function_name="verify_ssn",
                tool_call_id="call_red",
                arguments={"ssn": "123-45-6789"},
                result={"ok": True},
            )
        )
    )
    assert redacted_collector.recorded_events[0].text == "[redacted]"
    assert redacted_collector.recorded_events[1].payload["arguments"] == "[redacted]"
    assert redacted_collector.recorded_events[1].payload["result"] == "[redacted]"


@pytest.mark.asyncio
async def test_gateway_timeline_ingest_auth_and_rbac(tmp_path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = K8sControlPlane(default_namespace="pipecat-agents")
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'timeline.db'}")
    master_secret = "timeline-internal-master-secret-32-chars"
    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="timeline-jwt-secret-32-chars-minimum",
        session_token_secret="timeline-sess-secret-32-chars-min",
        internal_auth_secret=master_secret,
        livekit_api_key="lk-timeline",
        livekit_api_secret="timeline-lk-secret-32-chars-minimum",
        admin_email="admin@timeline.local",
        admin_password="SuperSecureAdminPassword123!",
        cookie_secure=False,
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=k8s, session_store=store
    )

    async with app.router.lifespan_context(app):
        # Create an active session in pipecat-agents
        await store.create_session(
            session_id="sess-tl-1",
            agent_name="support-bot",
            namespace="pipecat-agents",
            pod_name="support-bot-pod-1",
            revision="abc1234567",
            transport="livekit",
            metadata={
                "claimType": "warm",
                "releaseTrack": "stable",
                "captureTranscripts": True,
                "captureToolPayloads": True,
            },
        )

        # Build valid signed runner events batch
        collector = SessionTimelineCollector(session_id="sess-tl-1", pod_name="support-bot-pod-1")
        collector.record(
            category="transcript",
            event_type="user.transcript",
            actor="user",
            title="User transcript",
            text="Cancel my subscription please",
            offset_ms=1200,
            turn_index=1,
        )
        collector.record(
            category="tool",
            event_type="tool.completed",
            actor="tool",
            title="Tool completed: cancel_subscription",
            offset_ms=1550,
            duration_ms=320,
            turn_index=1,
            payload={
                "toolName": "cancel_subscription",
                "toolCallId": "tc_1",
                "arguments": {"plan": "pro"},
                "result": {"cancelled": True},
            },
        )
        collector.record(
            category="metric",
            event_type="metric.ttfb",
            actor="system",
            title="OpenAILLMService TTFB: 190ms",
            offset_ms=1900,
            duration_ms=190,
            turn_index=1,
            payload={"processor": "OpenAILLMService", "stage": "llm", "ttfbMs": 190.0},
        )
        collector.record(
            category="llm",
            event_type="llm.response",
            actor="bot",
            title="Assistant response",
            text="Your Pro plan has been cancelled.",
            offset_ms=1920,
            duration_ms=640,
            turn_index=1,
        )

        batch = SessionEventsBatchRequest(
            podName="support-bot-pod-1", events=collector.recorded_events
        )
        raw_body = batch.model_dump_json().encode("utf-8")
        cb_token = mint_callback_token(
            secret=callback_token_secret(SimpleNamespace(settings=settings)),  # type: ignore[arg-type]
            session_id="sess-tl-1",
            pod_name="support-bot-pod-1",
            ttl_seconds=600,
        )
        cb_key = runner_callback_key(master_secret, "pipecat-agents", "support-bot-pod-1")
        signed_hdrs = {
            "Content-Type": "application/json",
            "X-Pipecat-Callback-Token": cb_token,
            **sign_internal_request(
                cb_key, raw_body, method="POST", path="/internal/sessions/sess-tl-1/events"
            ),
        }

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Unauthenticated ingest -> 401
            unauth = await client.post("/internal/sessions/sess-tl-1/events", content=raw_body)
            assert unauth.status_code == 401

            # Authenticated ingest -> 200
            ok_ing = await client.post(
                "/internal/sessions/sess-tl-1/events", content=raw_body, headers=signed_hdrs
            )
            assert ok_ing.status_code == 200
            assert ok_ing.json()["accepted"] == 4

            # Replayed nonce -> 401
            replay = await client.post(
                "/internal/sessions/sess-tl-1/events", content=raw_body, headers=signed_hdrs
            )
            assert replay.status_code == 401

            # Complete session -> appends session.completed lifecycle event
            await store.complete_session("sess-tl-1", status="completed", exit_reason="user_hangup")

            # Admin fetches timeline -> sees lifecycle + transcript + tool call + turn breakdown
            login = await client.post(
                "/auth/login",
                json={
                    "email": "admin@timeline.local",
                    "password": "SuperSecureAdminPassword123!",
                },
            )
            assert login.status_code == 200

            tl_resp = await client.get("/v1/sessions/sess-tl-1/timeline")
            assert tl_resp.status_code == 200
            tl = tl_resp.json()
            assert tl["summary"]["turnCount"] == 1
            assert tl["summary"]["toolCallCount"] == 1
            assert tl["summary"]["avgLlmTtfbMs"] == 190.0
            assert len(tl["turns"]) == 1
            assert tl["turns"][0]["userText"] == "Cancel my subscription please"
            assert tl["turns"][0]["botText"] == "Your Pro plan has been cancelled."
            assert tl["turns"][0]["toolMs"] == 320.0
            ev_types = [e["eventType"] for e in tl["events"]]
            assert ev_types[0] == "session.started"
            assert ev_types[-1] == "session.completed"

            # Tenant user scoped to another namespace gets 403!
            await store.create_user(
                email="other@timeline.local",
                name="Other Tenant",
                role="viewer",
                password="OtherTenantPassword123!",
                allowed_namespaces=["pipecat-other"],
            )
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as other_c:
                await other_c.post(
                    "/auth/login",
                    json={
                        "email": "other@timeline.local",
                        "password": "OtherTenantPassword123!",
                    },
                )
                denied = await other_c.get("/v1/sessions/sess-tl-1/timeline")
                assert denied.status_code == 403
