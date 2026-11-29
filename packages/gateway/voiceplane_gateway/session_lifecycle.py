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

from voiceplane_gateway.context import GatewayContext, runner_client
from voiceplane_gateway.metrics import SESSIONS_ACTIVE, SESSIONS_COMPLETED
from voiceplane_gateway.org_quota import release_org_session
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
) -> bool:
    """Best-effort signed /stop to a runner pod. Returns True if acknowledged (2xx)."""
    try:
        headers = runner_command_headers(ctx, namespace, pod_name, b"", "/stop")
        async with runner_client(ctx) as client:
            resp = await client.post(f"{base_url}/stop", headers=headers, content=b"", timeout=10.0)
            return 200 <= resp.status_code < 300
    except Exception:
        logger.debug("Best-effort /stop to pod %s failed", pod_name)
        return False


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
    async with runner_client(ctx) as client:
        return await client.post(f"{base_url}{path}", headers=headers, content=raw, timeout=10.0)


async def _reuse_settings(
    ctx: GatewayContext, agent: str, namespace: str
) -> tuple[ReusePolicy, int]:
    """The agent's pod reuse policy. Falls back to Never (recycle the pod) when the agent can't
    be read, so a Kubernetes error never blocks the release."""
    reuse_policy = ReusePolicy.NEVER
    cooldown_seconds = 300
    if ctx.k8s.connected:
        try:
            spec_agent = await ctx.k8s.get_agent_cached(agent, namespace=namespace)
        except Exception as exc:
            logger.warning(
                "Reading agent %s/%s for its reuse policy failed; recycling the pod: %s",
                namespace,
                agent,
                exc,
            )
            return reuse_policy, cooldown_seconds
        if spec_agent is not None:
            reuse_policy = spec_agent.spec.scaling.reusePolicy
            cooldown_seconds = spec_agent.spec.scaling.cooldownSeconds
    return reuse_policy, cooldown_seconds


RELEASE_RETRY_KEY = "voiceplane:release-retry"


def _release_retry_entry(session: SessionRecordResponse) -> str:
    return json.dumps(
        {
            "sessionId": session.sessionId,
            "namespace": session.namespace,
            "agentName": session.agentName,
            "podName": session.podName,
            "revision": session.revision,
        },
        separators=(",", ":"),
    )


_REUSABLE_STATUSES = frozenset({"completed", "cancelled"})


async def release_session_pod(
    ctx: GatewayContext,
    session: SessionRecordResponse,
    *,
    retry: bool = False,
    force_recycle: bool = False,
) -> None:
    """Release a finished session's pod; raises if the release could not be completed.

    On a ``retry`` the Redis half may already have succeeded the first time (ownership gone)
    with only the pod label patch failing; then the pod is labelled for recycling directly.
    Unhealthy terminal statuses (``error``, ``timeout``) or an unacknowledged ``/stop`` force
    ``ReusePolicy.NEVER`` so a hung or dirty runner is never recycled into the warm pool (H-8).
    """
    sess_status = getattr(session, "status", None)
    if force_recycle or (sess_status is not None and sess_status not in _REUSABLE_STATUSES):
        reuse_policy, cooldown_seconds = ReusePolicy.NEVER, 300
    else:
        reuse_policy, cooldown_seconds = await _reuse_settings(
            ctx, session.agentName, session.namespace
        )
    released = await ctx.pool.release_pod(
        session_id=session.sessionId,
        namespace=session.namespace,
        agent=session.agentName,
        pod_name=session.podName,
        revision=session.revision,
        reuse_policy=reuse_policy,
        cooldown_seconds=cooldown_seconds,
    )
    if retry and not released:
        await ctx.pool.recycle_if_unowned(
            session.namespace,
            session.podName,
            agent=session.agentName,
            revision=session.revision,
        )


async def retry_pending_releases(ctx: GatewayContext, limit: int = 200) -> int:
    """Retry pod releases that failed after their session was already marked finished.

    Called by the reaper. A release is idempotent (owner compare-and-delete in Lua), so a
    retry that races another replica's retry is harmless. Returns how many were completed.
    """
    entries = await ctx.redis.hgetall(RELEASE_RETRY_KEY)
    done = 0
    for session_id, raw in list(entries.items())[:limit]:
        try:
            data = json.loads(raw)
            session = await ctx.sessions.get_session(str(session_id))
            if session is not None:
                await release_session_pod(ctx, session, retry=True)
            else:
                logger.info("Dropping release retry for unknown session %s", data)
            await ctx.redis.hdel(RELEASE_RETRY_KEY, session_id)
            done += 1
        except Exception as exc:
            logger.warning("Pod release retry for session %s failed: %s", session_id, exc)
    return done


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

    Once the row is marked finished there is no second chance to run this, so every cleanup
    step below runs on its own: one failing step is logged and never skips the others. A
    failed pod release is queued for the reaper to retry.
    """
    updated = await ctx.sessions.complete_session(
        session.sessionId,
        status=status,
        exit_reason=exit_reason,
        runner_metrics=runner_metrics,
    )
    if updated is None:
        return None

    # Use the freshly committed record (updated) rather than the caller's possibly stale
    # snapshot for pod release, retry queuing, room cleanup, metrics, and webhooks (H-8).
    effective = (
        updated if hasattr(updated, "sessionId") and hasattr(updated, "podName") else session
    )
    sid = effective.sessionId

    async def step(name: str, coro: Any) -> bool:
        try:
            await coro
            return True
        except Exception as exc:
            logger.warning("finish_session %s: %s failed: %s", sid, name, exc)
            return False

    stop_ack = True
    if stop_runner:
        stop_ack = False

        async def _stop() -> None:
            nonlocal stop_ack
            claimed = await ctx.pool.get_session_pod(sid)
            if claimed is not None:
                stop_ack = await post_runner_stop(
                    ctx, claimed.namespace, claimed.pod_name, claimed.base_url
                )

        await step("runner stop", _stop())

    force_recycle = (status not in _REUSABLE_STATUSES) or (stop_runner and not stop_ack)
    if not await step(
        "pod release",
        release_session_pod(ctx, effective, force_recycle=force_recycle),
    ):
        await step(
            "queue release retry",
            ctx.redis.hset(RELEASE_RETRY_KEY, sid, _release_retry_entry(effective)),
        )
    await step(
        "token cleanup",
        ctx.redis.delete(runner_access_token_key(sid), client_session_token_key(sid)),
    )
    await step("quota slot release", release_org_session(ctx.redis, effective.namespace, sid))

    # roomName is gateway-owned metadata (runner metrics live under runnerMetrics)
    meta = effective.metadata or {}
    room_name = meta.get("roomName")
    if isinstance(room_name, str) and room_name:
        await step(
            "room lock cleanup",
            ctx.redis.delete(
                livekit_room_lock_key(room_name),
                livekit_sip_dispatched_key(room_name),
            ),
        )
        if delete_livekit_room:

            async def _delete_lk_room() -> None:
                lk = await resolve_agent_livekit_provisioner(
                    ctx, effective.agentName, effective.namespace
                )
                if lk is not None:
                    await lk.delete_room_best_effort(room_name)

            await step("LiveKit room delete", _delete_lk_room())

    daily_room_name = meta.get("dailyRoomName")
    if (
        (delete_livekit_room or stop_runner)
        and effective.transport == "daily"
        and isinstance(daily_room_name, str)
        and daily_room_name
    ):

        async def _delete_daily_room() -> None:
            daily_prov = await resolve_agent_daily_provisioner(
                ctx, effective.agentName, effective.namespace
            )
            await daily_prov.delete_room_best_effort(daily_room_name)

        await step("Daily room delete", _delete_daily_room())

    try:
        active_gauge = SESSIONS_ACTIVE.labels(agent=effective.agentName)
        if active_gauge._value.get() > 0:
            active_gauge.dec()
        SESSIONS_COMPLETED.labels(agent=effective.agentName, status=status).inc()
    except Exception:  # pragma: no cover - metrics never fail the finish
        logger.debug("Session metrics update failed", exc_info=True)
    evt = "session.error" if status == "error" else "session.completed"
    await step(
        "completion webhook",
        emit_event(
            ctx,
            evt,
            {
                "sessionId": sid,
                "agentName": effective.agentName,
                "status": status,
                "durationMs": updated.durationMs,
                "exitReason": exit_reason,
                "metrics": runner_metrics or {},
            },
            namespace=effective.namespace,
        ),
    )
    return updated
