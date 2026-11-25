"""Gateway <-> runner signing and the single, idempotent session-finish path.

Every place that ends a session (runner completion callback, control-plane stop) goes through
:func:`finish_session` so a pod is released exactly once, and only by the session that currently
owns it.
"""

from __future__ import annotations

import json
import logging
import secrets
from typing import Any

import httpx
from voiceplane_common.auth import (
    callback_token_key,
    runner_callback_key,
    runner_command_key,
    sign_internal_request,
)
from voiceplane_common.constants import ReusePolicy
from voiceplane_common.models import SessionRecordResponse

from voiceplane_gateway.context import GatewayContext
from voiceplane_gateway.metrics import SESSIONS_ACTIVE, SESSIONS_COMPLETED
from voiceplane_gateway.transports.daily import resolve_agent_daily_provisioner
from voiceplane_gateway.transports.livekit import (
    livekit_room_lock_key,
    livekit_sip_dispatched_key,
    resolve_agent_livekit_provisioner,
)
from voiceplane_gateway.webhooks import emit_event

logger = logging.getLogger("voiceplane_gateway.session_lifecycle")


def _master(ctx: GatewayContext) -> str:
    secret = ctx.settings.internal_auth_secret
    if not secret:
        raise RuntimeError("VOICEPLANE_INTERNAL_AUTH_SECRET is required")
    return secret


def runner_command_headers(
    ctx: GatewayContext, namespace: str, pod_name: str, body: bytes, path: str
) -> dict[str, str]:
    """Sign a gateway -> runner command with the key derived for that one pod."""
    key = runner_command_key(_master(ctx), namespace, pod_name)
    return sign_internal_request(key, body, method="POST", path=path)


def runner_callback_verification_key(ctx: GatewayContext, namespace: str, pod_name: str) -> str:
    return runner_callback_key(_master(ctx), namespace, pod_name)


def callback_token_secret(ctx: GatewayContext) -> str:
    return callback_token_key(_master(ctx))


def new_session_secret() -> str:
    return secrets.token_urlsafe(32)


def runner_access_token_key(session_id: str) -> str:
    return f"voiceplane:runner-token:{session_id}"


def client_session_token_key(session_id: str) -> str:
    return f"voiceplane:client-token:{session_id}"


async def post_runner_stop(
    ctx: GatewayContext, namespace: str, pod_name: str, base_url: str
) -> None:
    """Best-effort signed /stop to a runner pod."""
    try:
        headers = runner_command_headers(ctx, namespace, pod_name, b"", "/stop")
        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            await client.post(f"{base_url}/stop", headers=headers, content=b"")
    except Exception:
        logger.debug("Best-effort /stop to pod %s failed", pod_name)


async def post_runner_command(
    ctx: GatewayContext,
    namespace: str,
    pod_name: str,
    base_url: str,
    path: str,
    payload: dict[str, Any],
) -> httpx.Response:
    """Send a signed internal JSON POST command (e.g. /dtmf, /transfer) to an active runner pod."""
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    headers.update(runner_command_headers(ctx, namespace, pod_name, raw, path))
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
        return await client.post(f"{base_url}{path}", headers=headers, content=raw)


async def _reuse_settings(
    ctx: GatewayContext, agent: str, namespace: str
) -> tuple[ReusePolicy, int]:
    reuse_policy = ReusePolicy.NEVER
    cooldown_seconds = 300
    if ctx.k8s.connected:
        spec_agent = await ctx.k8s.get_agent(agent, namespace=namespace)
        if spec_agent is not None:
            reuse_policy = spec_agent.spec.scaling.reusePolicy
            cooldown_seconds = spec_agent.spec.scaling.cooldownSeconds
    return reuse_policy, cooldown_seconds


async def finish_session(
    ctx: GatewayContext,
    session: SessionRecordResponse,
    *,
    status: str,
    exit_reason: str | None,
    runner_metrics: dict[str, Any] | None = None,
    stop_runner: bool = False,
    delete_livekit_room: bool = False,
) -> SessionRecordResponse | None:
    """Finish an active session exactly once and release its pod.

    Returns the updated record, or ``None`` if the session was already finished, in which
    case nothing else is touched (a stale or duplicate callback cannot release a pod that has
    since been handed to another session).
    """
    updated = await ctx.sessions.complete_session(
        session.sessionId,
        status=status,
        exit_reason=exit_reason,
        runner_metrics=runner_metrics,
    )
    if updated is None:
        return None

    claimed = await ctx.pool.get_session_pod(session.sessionId)
    if stop_runner and claimed is not None:
        await post_runner_stop(ctx, claimed.namespace, claimed.pod_name, claimed.base_url)

    reuse_policy, cooldown_seconds = await _reuse_settings(
        ctx, session.agentName, session.namespace
    )
    await ctx.pool.release_pod(
        session_id=session.sessionId,
        namespace=session.namespace,
        agent=session.agentName,
        pod_name=session.podName,
        revision=session.revision,
        reuse_policy=reuse_policy,
        cooldown_seconds=cooldown_seconds,
    )
    await ctx.redis.delete(
        runner_access_token_key(session.sessionId),
        client_session_token_key(session.sessionId),
    )

    # roomName is gateway-owned metadata (runner metrics live under runnerMetrics)
    meta = session.metadata or {}
    room_name = meta.get("roomName")
    if isinstance(room_name, str) and room_name:
        await ctx.redis.delete(
            livekit_room_lock_key(room_name),
            livekit_sip_dispatched_key(room_name),
        )
        if delete_livekit_room:
            lk = await resolve_agent_livekit_provisioner(
                ctx, session.agentName, session.namespace
            )
            if lk is not None:
                await lk.delete_room_best_effort(room_name)

    daily_room_name = meta.get("dailyRoomName")
    if (
        (delete_livekit_room or stop_runner)
        and session.transport == "daily"
        and isinstance(daily_room_name, str)
        and daily_room_name
    ):
        daily_prov = await resolve_agent_daily_provisioner(
            ctx, session.agentName, session.namespace
        )
        await daily_prov.delete_room_best_effort(daily_room_name)

    active_gauge = SESSIONS_ACTIVE.labels(agent=session.agentName)
    if active_gauge._value.get() > 0:
        active_gauge.dec()
    SESSIONS_COMPLETED.labels(agent=session.agentName, status=status).inc()
    evt = "session.error" if status == "error" else "session.completed"
    await emit_event(
        ctx,
        evt,
        {
            "sessionId": session.sessionId,
            "agentName": session.agentName,
            "status": status,
            "durationMs": updated.durationMs,
            "exitReason": exit_reason,
            "metrics": runner_metrics or {},
        },
        namespace=session.namespace,
    )
    return updated
