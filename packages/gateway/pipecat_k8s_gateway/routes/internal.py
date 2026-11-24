"""Internal runner callback endpoints (cluster-internal only)."""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from pipecat_k8s_common.auth import verify_callback_token, verify_internal_request
from pipecat_k8s_common.constants import ReusePolicy
from pipecat_k8s_common.models import SessionCompletionRequest

from pipecat_k8s_gateway.context import GatewayContext
from pipecat_k8s_gateway.metrics import SESSIONS_ACTIVE, SESSIONS_COMPLETED
from pipecat_k8s_gateway.webhooks import emit_event

logger = logging.getLogger("pipecat_k8s_gateway.routes.internal")

router = APIRouter(prefix="/internal")


@router.post("/sessions/{session_id}/complete")
async def session_complete(
    session_id: str,
    payload: SessionCompletionRequest,
    request: Request,
) -> dict[str, bool]:
    ctx: GatewayContext = request.app.state.ctx
    cb_token = request.headers.get("X-Pipecat-Callback-Token")
    sig_hdr = request.headers.get("X-Pipecat-Signature")
    ts_hdr = request.headers.get("X-Pipecat-Timestamp")
    nonce_hdr = request.headers.get("X-Pipecat-Nonce")
    ver_hdr = request.headers.get("X-Pipecat-Sig-Version")

    hmac_authenticated = False
    if sig_hdr and ctx.settings.internal_auth_secret:
        raw_body = await request.body()
        ok = verify_internal_request(
            secret=ctx.settings.internal_auth_secret,
            body=raw_body,
            timestamp_header=ts_hdr,
            signature_header=sig_hdr,
            method=request.method,
            path=request.url.path,
            nonce_header=nonce_hdr,
            version_header=ver_hdr,
        )
        if not ok:
            raise HTTPException(status_code=401, detail="Invalid internal HMAC signature")
        if nonce_hdr:
            was_fresh = await ctx.redis.set(f"pipecat:intnonce:{nonce_hdr}", "1", nx=True, ex=90)
            if not was_fresh:
                raise HTTPException(status_code=401, detail="Replayed internal request nonce")
        hmac_authenticated = True

    session = await ctx.sessions.get_session(session_id)

    cb_authenticated = False
    if not hmac_authenticated and cb_token and session is not None:
        cb_secret = ctx.settings.internal_auth_secret or ctx.settings.session_token_secret
        verified = verify_callback_token(
            secret=cb_secret,
            token=cb_token,
            expected_session_id=session_id,
            expected_pod_name=session.podName,
        )
        if verified is None:
            raise HTTPException(status_code=401, detail="Invalid session callback token")
        cb_authenticated = True

    if not (hmac_authenticated or cb_authenticated):
        raise HTTPException(status_code=401, detail="Internal authentication required")

    if session is None:
        return {"recorded": False}

    reuse_policy = ReusePolicy.NEVER
    cooldown_seconds = 300
    if ctx.k8s.connected:
        agent = await ctx.k8s.get_agent(session.agentName, namespace=session.namespace)
        if agent is not None:
            reuse_policy = agent.spec.scaling.reusePolicy
            cooldown_seconds = agent.spec.scaling.cooldownSeconds

    # Always release the authoritative session.podName (never trust caller-supplied podName)
    await ctx.pool.release_pod(
        session_id=session_id,
        namespace=session.namespace,
        agent=session.agentName,
        pod_name=session.podName,
        revision=session.revision,
        reuse_policy=reuse_policy,
        cooldown_seconds=cooldown_seconds,
    )

    room_name = (session.metadata or {}).get("roomName")
    if isinstance(room_name, str) and room_name:
        await ctx.redis.delete(f"pipecat:lkroom:{room_name}")

    if session.status == "active":
        updated = await ctx.sessions.complete_session(
            session_id=session_id,
            status=payload.status,
            exit_reason=payload.exitReason,
            extra_metadata=payload.metrics,
        )
        SESSIONS_ACTIVE.labels(agent=session.agentName).dec()
        SESSIONS_COMPLETED.labels(agent=session.agentName, status=payload.status).inc()
        evt = "session.error" if payload.status == "error" else "session.completed"
        await emit_event(
            ctx,
            evt,
            {
                "sessionId": session_id,
                "agentName": session.agentName,
                "status": payload.status,
                "durationMs": updated.durationMs if updated else None,
                "exitReason": payload.exitReason,
                "metrics": payload.metrics,
            },
            namespace=session.namespace,
        )

    logger.info(
        "Session %s (%s) completed with status=%s (pod=%s)",
        session_id,
        session.agentName,
        payload.status,
        session.podName,
    )
    return {"recorded": True}
