"""Internal runner callback endpoints (cluster-internal only)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError
from voiceplane_common.auth import verify_callback_token, verify_internal_request
from voiceplane_common.models import (
    SessionCompletionRequest,
    SessionEventsBatchRequest,
    SessionRecordResponse,
)

from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.deps import get_ctx
from voiceplane_gateway.session_lifecycle import (
    callback_token_secret,
    finish_session,
    runner_callback_verification_key,
)
from voiceplane_gateway.timeline_privacy import (
    META_CAPTURE_TOOL_PAYLOADS,
    META_CAPTURE_TRANSCRIPTS,
    redact_ingested_events,
)

logger = logging.getLogger("voiceplane_gateway.routes.internal")

_FINAL_FLUSH_GRACE = timedelta(seconds=60)


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=UTC)

router = APIRouter(prefix="/internal")


async def _authenticate_internal_session_callback(
    ctx: GatewayContext, session_id: str, request: Request
) -> tuple[SessionRecordResponse, bytes]:
    """Authenticate a Runner -> Gateway callback using callback token + per-pod v2 HMAC + nonce."""
    if not ctx.settings.internal_auth_secret:
        raise HTTPException(status_code=503, detail="Internal authentication is not configured")

    session = await ctx.sessions.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=401, detail="Internal authentication required")

    cb_token = request.headers.get("X-Voiceplane-Callback-Token") or ""
    if (
        verify_callback_token(
            secret=callback_token_secret(ctx),
            token=cb_token,
            expected_session_id=session_id,
            expected_pod_name=session.podName,
        )
        is None
    ):
        raise HTTPException(status_code=401, detail="Internal authentication required")

    raw_body = await request.body()
    nonce_hdr = request.headers.get("X-Voiceplane-Nonce")
    if not verify_internal_request(
        secret=runner_callback_verification_key(ctx, session.namespace, session.podName),
        body=raw_body,
        timestamp_header=request.headers.get("X-Voiceplane-Timestamp"),
        signature_header=request.headers.get("X-Voiceplane-Signature"),
        method=request.method,
        path=request.url.path,
        nonce_header=nonce_hdr,
        version_header=request.headers.get("X-Voiceplane-Sig-Version"),
    ):
        raise HTTPException(status_code=401, detail="Internal authentication required")
    if not await ctx.redis.set(f"voiceplane:intnonce:{nonce_hdr}", "1", nx=True, ex=90):
        raise HTTPException(status_code=401, detail="Replayed internal request nonce")
    return session, raw_body


@router.post("/sessions/{session_id}/events")
async def ingest_session_events(session_id: str, request: Request) -> dict[str, int]:
    """Runner -> gateway batched call-timeline event ingestion (transcripts, tools, latencies)."""
    ctx = get_ctx(request)
    session, raw_body = await _authenticate_internal_session_callback(ctx, session_id, request)
    try:
        payload = SessionEventsBatchRequest.model_validate_json(raw_body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="Invalid session events payload") from exc
    if payload.podName != session.podName:
        raise HTTPException(status_code=401, detail="Internal authentication required")
    # C1: a finished session takes no more events, apart from the runner's final flush racing
    # the completion callback.
    if session.status != "active" and (
        session.endedAt is None
        or datetime.now(UTC) - _aware(session.endedAt) > _FINAL_FLUSH_GRACE
    ):
        raise HTTPException(status_code=409, detail="Session has already finished")
    events = redact_ingested_events(
        payload.events,
        transcripts=bool(session.metadata.get(META_CAPTURE_TRANSCRIPTS, False)),
        tool_payloads=bool(session.metadata.get(META_CAPTURE_TOOL_PAYLOADS, False)),
    )
    accepted = await ctx.sessions.append_session_events(session_id, events)
    return {"accepted": accepted}


@router.post("/sessions/{session_id}/complete")
async def session_complete(session_id: str, request: Request) -> dict[str, bool]:
    """Runner -> gateway completion callback."""
    ctx = get_ctx(request)
    session, raw_body = await _authenticate_internal_session_callback(ctx, session_id, request)

    # Parse only after authentication, so unauthenticated callers learn nothing.
    try:
        payload = SessionCompletionRequest.model_validate_json(raw_body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail="Invalid completion payload") from exc
    if payload.podName != session.podName:
        raise HTTPException(status_code=401, detail="Internal authentication required")

    updated = await finish_session(
        ctx,
        session,
        status=payload.status,
        exit_reason=payload.exitReason,
        runner_metrics=payload.metrics,
    )
    if updated is None:
        logger.info("Ignoring completion for already-finished session %s", session_id)
        return {"recorded": False}

    logger.info(
        "Session %s (%s) completed with status=%s (pod=%s)",
        session_id,
        session.agentName,
        payload.status,
        session.podName,
    )
    return {"recorded": True}
