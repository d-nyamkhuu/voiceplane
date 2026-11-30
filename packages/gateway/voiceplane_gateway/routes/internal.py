"""Internal runner callback endpoints (cluster-internal only)."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import ValidationError
from voiceplane_common.auth import (
    pool_demand_key,
    verify_callback_token,
    verify_internal_request,
)
from voiceplane_common.models import (
    SessionCompletionRequest,
    SessionEventsBatchRequest,
    SessionRecordResponse,
)

from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.deps import get_ctx
from voiceplane_gateway.recording_storage import normalize_recording_content_type
from voiceplane_gateway.routes.public import handle_livekit_webhook_request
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


MAX_RECORDING_BYTES = 26_214_400  # 25 MiB
MAX_INTERNAL_JSON_BYTES = 2 * 1024 * 1024  # 2 MiB cap for /events and /complete
_INTERNAL_NONCE_TTL_SECONDS = 150  # >= 2 * max_skew_seconds (120s) + 30s buffer


async def _read_body_limited(request: Request, *, max_bytes: int) -> bytes:
    """Read request body incrementally and abort with 413 as soon as ``max_bytes`` is exceeded."""
    cl = request.headers.get("content-length")
    if cl and cl.isdigit() and int(cl) > max_bytes:
        raise HTTPException(
            status_code=413, detail=f"Request payload exceeds {max_bytes} byte limit"
        )
    buf = bytearray()
    async for chunk in request.stream():
        if not chunk:
            continue
        if len(buf) + len(chunk) > max_bytes:
            raise HTTPException(
                status_code=413, detail=f"Request payload exceeds {max_bytes} byte limit"
            )
        buf.extend(chunk)
    return bytes(buf)


async def _verify_internal_session_headers(
    ctx: GatewayContext,
    session_id: str,
    request: Request,
) -> SessionRecordResponse:
    """Authenticate session existence and ``X-Voiceplane-Callback-Token`` before reading body."""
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
    return session


async def _read_and_verify_internal_body(
    ctx: GatewayContext,
    session: SessionRecordResponse,
    request: Request,
    *,
    max_body_bytes: int = MAX_INTERNAL_JSON_BYTES,
) -> bytes:
    """Read bounded callback body, verify per-pod v2 HMAC signature, and enforce replay nonce."""
    raw_body = await _read_body_limited(request, max_bytes=max_body_bytes)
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
    if not await ctx.redis.set(
        f"voiceplane:intnonce:{nonce_hdr}", "1", nx=True, ex=_INTERNAL_NONCE_TTL_SECONDS
    ):
        raise HTTPException(status_code=401, detail="Replayed internal request nonce")
    return raw_body


async def _authenticate_internal_session_callback(
    ctx: GatewayContext,
    session_id: str,
    request: Request,
    *,
    max_body_bytes: int = MAX_INTERNAL_JSON_BYTES,
) -> tuple[SessionRecordResponse, bytes]:
    """Authenticate a Runner -> Gateway callback using callback token + per-pod v2 HMAC + nonce."""
    session = await _verify_internal_session_headers(ctx, session_id, request)
    raw_body = await _read_and_verify_internal_body(
        ctx, session, request, max_body_bytes=max_body_bytes
    )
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
        session.endedAt is None or datetime.now(UTC) - _aware(session.endedAt) > _FINAL_FLUSH_GRACE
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


@router.post("/sessions/{session_id}/recording")
async def upload_session_recording(
    session_id: str,
    request: Request,
    duration_ms: int | None = Query(default=None, ge=0),
) -> dict[str, Any]:
    """Runner -> gateway signed call recording upload (<= 25 MiB, stored outside the OLTP DB)."""
    ctx = get_ctx(request)
    content_type = normalize_recording_content_type(request.headers.get("content-type"))
    if content_type is None:
        raise HTTPException(
            status_code=415,
            detail="Unsupported recording media type; only audio/* formats are allowed",
        )
    if ctx.recordings is None:
        raise HTTPException(status_code=503, detail="Recording storage backend is not configured")

    # M-9: authenticate session existence and X-Voiceplane-Callback-Token before acquiring a
    # recording upload slot so unauthenticated callers cannot queue ahead of real runners.
    session = await _verify_internal_session_headers(ctx, session_id, request)

    # GW-3: at most N recordings are buffered in this process at once. Waiting uploads stay
    # unread in the socket, so a shift-end burst costs latency instead of an OOMKill that
    # would drop every live call proxied by this pod.
    async with _recording_upload_slots():
        return await _store_recording(ctx, session, request, content_type, duration_ms)


_RECORDING_UPLOAD_SLOTS: asyncio.Semaphore | None = None
MAX_CONCURRENT_RECORDING_UPLOADS = 8


def _recording_upload_slots() -> asyncio.Semaphore:
    global _RECORDING_UPLOAD_SLOTS
    if _RECORDING_UPLOAD_SLOTS is None:
        _RECORDING_UPLOAD_SLOTS = asyncio.Semaphore(MAX_CONCURRENT_RECORDING_UPLOADS)
    return _RECORDING_UPLOAD_SLOTS


async def _store_recording(
    ctx: Any,
    session: SessionRecordResponse,
    request: Request,
    content_type: str,
    duration_ms: int | None,
) -> dict[str, Any]:
    session_id = session.sessionId
    raw_body = await _read_and_verify_internal_body(
        ctx, session, request, max_body_bytes=MAX_RECORDING_BYTES
    )
    if len(raw_body) == 0:
        raise HTTPException(status_code=400, detail="Recording payload must not be empty")

    resolved_duration = duration_ms
    if resolved_duration is None:
        hdr_dur = request.headers.get("X-Voiceplane-Duration-Ms")
        if hdr_dur and hdr_dur.isdigit():
            resolved_duration = int(hdr_dur)

    storage_uri = await ctx.recordings.put(
        namespace=session.namespace,
        session_id=session_id,
        data=raw_body,
        content_type=content_type,
    )
    try:
        await ctx.sessions.save_session_recording(
            session_id=session_id,
            namespace=session.namespace,
            agent_name=session.agentName,
            content_type=content_type,
            audio_bytes=None,
            size_bytes=len(raw_body),
            duration_ms=resolved_duration,
            storage_uri=storage_uri,
        )
    except Exception:
        try:
            await ctx.recordings.delete(storage_uri)
        except Exception:
            logger.warning("Failed to clean up orphaned recording %s", storage_uri)
        raise

    await ctx.sessions.update_session_metadata(
        session_id,
        {
            "hasRecording": True,
            "recordingSizeBytes": len(raw_body),
            "recordingContentType": content_type,
        },
    )
    return {
        "stored": True,
        "sessionId": session_id,
        "sizeBytes": len(raw_body),
        "contentType": content_type,
        "storageUri": storage_uri,
    }


@router.post("/livekit/webhook")
async def internal_livekit_webhook(request: Request) -> dict[str, Any]:
    """Cluster-internal LiveKit SIP webhook endpoint."""
    return await handle_livekit_webhook_request(get_ctx(request), request)


@router.get("/pool/demand")
async def pool_demand(request: Request) -> dict[str, Any]:
    """Cold-start waiters on this replica, polled by the leader Operator.

    Demand stays out of the API server (as in KEDA's HTTP add-on and Knative's activator):
    each Gateway replica counts its own waiting session starts, and a crashed replica's
    demand disappears with its requests. Signed with a key derived for this purpose only;
    a replayed poll just reads the counts again, so no nonce store is needed.
    """
    ctx = get_ctx(request)
    secret = ctx.settings.internal_auth_secret
    if not secret:
        raise HTTPException(status_code=503, detail="Internal authentication is not configured")
    if not verify_internal_request(
        secret=pool_demand_key(secret),
        body=b"",
        timestamp_header=request.headers.get("X-Voiceplane-Timestamp"),
        signature_header=request.headers.get("X-Voiceplane-Signature"),
        method="GET",
        path=request.url.path,
        nonce_header=request.headers.get("X-Voiceplane-Nonce"),
        version_header=request.headers.get("X-Voiceplane-Sig-Version"),
    ):
        raise HTTPException(status_code=401, detail="Internal authentication required")
    return {"demand": ctx.pool.demand_snapshot()}
