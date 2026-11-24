"""Internal runner callback endpoints (cluster-internal only)."""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request
from pipecat_k8s_common.auth import verify_internal_request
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
    if ctx.settings.internal_auth_secret:
        raw_body = await request.body()
        ok = verify_internal_request(
            secret=ctx.settings.internal_auth_secret,
            body=raw_body,
            timestamp_header=request.headers.get("X-Pipecat-Timestamp"),
            signature_header=request.headers.get("X-Pipecat-Signature"),
        )
        if not ok:
            raise HTTPException(status_code=401, detail="Invalid internal HMAC signature")
    session = await ctx.sessions.get_session(session_id)
    if session is None:
        return {"recorded": False}

    reuse_policy = ReusePolicy.NEVER
    cooldown_seconds = 300
    if ctx.k8s.connected:
        agent = await ctx.k8s.get_agent(session.agentName, namespace=session.namespace)
        if agent is not None:
            reuse_policy = agent.spec.scaling.reusePolicy
            cooldown_seconds = agent.spec.scaling.cooldownSeconds

    await ctx.pool.release_pod(
        session_id=session_id,
        namespace=session.namespace,
        agent=session.agentName,
        pod_name=payload.podName or session.podName,
        revision=session.revision,
        reuse_policy=reuse_policy,
        cooldown_seconds=cooldown_seconds,
    )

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
        payload.podName,
    )
    return {"recorded": True}
