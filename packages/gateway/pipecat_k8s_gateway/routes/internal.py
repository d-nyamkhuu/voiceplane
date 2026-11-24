"""Internal runner callback endpoints (cluster-internal only)."""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from pipecat_k8s_common.auth import verify_callback_token, verify_internal_request
from pipecat_k8s_common.models import SessionCompletionRequest
from pydantic import ValidationError

from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.session_lifecycle import (
    callback_token_secret,
    finish_session,
    runner_callback_verification_key,
)

logger = logging.getLogger("pipecat_k8s_gateway.routes.internal")

router = APIRouter(prefix="/internal")


@router.post("/sessions/{session_id}/complete")
async def session_complete(session_id: str, request: Request) -> dict[str, bool]:
    """Runner -> gateway completion callback.

    Requires BOTH:
    - the session-bound callback token the gateway minted at activation (signed with a key
      no runner ever sees), proving the caller was given *this* session; and
    - a v2 HMAC signature made with the key derived for the session's own pod.
    Neither the cluster master secret nor another pod's key is available to tenant code.
    """
    ctx: GatewayContext = request.app.state.ctx
    if not ctx.settings.internal_auth_secret:
        raise HTTPException(status_code=503, detail="Internal authentication is not configured")

    session = await ctx.sessions.get_session(session_id)
    if session is None:
        # Same response as a bad credential: don't reveal which session IDs exist.
        raise HTTPException(status_code=401, detail="Internal authentication required")

    cb_token = request.headers.get("X-Pipecat-Callback-Token") or ""
    if verify_callback_token(
        secret=callback_token_secret(ctx),
        token=cb_token,
        expected_session_id=session_id,
        expected_pod_name=session.podName,
    ) is None:
        raise HTTPException(status_code=401, detail="Internal authentication required")

    raw_body = await request.body()
    nonce_hdr = request.headers.get("X-Pipecat-Nonce")
    if not verify_internal_request(
        secret=runner_callback_verification_key(ctx, session.namespace, session.podName),
        body=raw_body,
        timestamp_header=request.headers.get("X-Pipecat-Timestamp"),
        signature_header=request.headers.get("X-Pipecat-Signature"),
        method=request.method,
        path=request.url.path,
        nonce_header=nonce_hdr,
        version_header=request.headers.get("X-Pipecat-Sig-Version"),
    ):
        raise HTTPException(status_code=401, detail="Internal authentication required")
    if not await ctx.redis.set(f"pipecat:intnonce:{nonce_hdr}", "1", nx=True, ex=90):
        raise HTTPException(status_code=401, detail="Replayed internal request nonce")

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
