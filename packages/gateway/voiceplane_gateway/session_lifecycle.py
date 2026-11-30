"""Gateway <-> runner signing and the single, idempotent session-finish path.

Every place that ends a session (runner completion callback, control-plane stop) goes through
:func:`finish_session` so a pod is released exactly once, and only by the session that currently
owns it.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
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


_REUSABLE_STATUSES = frozenset({"completed", "cancelled"})


async def release_session_pod(
    ctx: GatewayContext,
    session: SessionRecordResponse,
    *,
    force_recycle: bool = False,
) -> None:
    """Release a finished session's pod; raises if the release could not be completed.

    Unhealthy terminal statuses (``error``, ``timeout``) or an unacknowledged ``/stop`` force
    ``ReusePolicy.NEVER`` so a hung or dirty runner is never recycled into the warm pool.
    A release that fails here is not queued: the reaper later finds the pod still labelled
    with a finished session and releases it then (level-triggered, see
    :func:`release_stale_session_pods`).
    """
    sess_status = getattr(session, "status", None)
    if force_recycle or (sess_status is not None and sess_status not in _REUSABLE_STATUSES):
        reuse_policy, cooldown_seconds = ReusePolicy.NEVER, 300
    else:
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


async def release_stale_session_pods(ctx: GatewayContext, *, grace_seconds: float = 90.0) -> int:
    """Release pods still labelled with a session that does not hold them.

    The reaper's pod-side pass. Every pool write is conditional on the session label, so a
    release that failed after its session row was finished leaves the pod ACTIVE or DRAINING
    with that session's id; this finds those pods in the watch cache and releases them. It
    also releases a pod labelled with an *active* session whose record names another pod: a
    second pod left labelled by a claim (a failed rollback of an unusable pod, or a claim
    patch that landed after the Gateway had moved on), which would otherwise hold a
    ``maxAgents`` slot for the whole call.

    The pod released is always the one found here, never ``session.podName``: with two pods
    labelled for one session, releasing the recorded pod would leave the stale one forever.
    It is always recycled (never returned warm). Sessions younger than ``grace_seconds`` are
    skipped, so a claim whose row is still being written is never mistaken for an orphan.
    Returns how many pods were released.
    """
    cache = getattr(ctx.pool, "cache", None)
    if cache is None or not cache.synced:
        return 0
    now = time.time()
    released = 0
    for pod in cache.pods():
        if not pod.session_id or not pod.occupies_slot:
            continue
        started = pod.session_started_at
        if started is None or now - started < grace_seconds:
            continue
        session = await ctx.sessions.get_session(pod.session_id)
        if (
            session is not None
            and session.status == "active"
            and (not session.podName or (session.namespace, session.podName) == pod.key)
        ):
            continue
        try:
            await ctx.pool.release_pod(
                session_id=pod.session_id,
                namespace=pod.namespace,
                agent=pod.agent,
                pod_name=pod.name,
                revision=pod.revision,
                reuse_policy=ReusePolicy.NEVER,
            )
            released += 1
            logger.warning(
                "Released pod %s/%s held by %s session %s",
                pod.namespace,
                pod.name,
                "unknown"
                if session is None
                else ("another pod's" if session.status == "active" else "finished"),
                pod.session_id,
            )
        except Exception as exc:
            logger.warning("Could not release stale pod %s/%s: %s", pod.namespace, pod.name, exc)
    return released


async def finish_session_of_lost_pod(ctx: GatewayContext, pod: Any, reason: str) -> bool:
    """End the session of a pod that was deleted or exited mid-call.

    Fed by the pod watch (``PodCache.on_call_pod_lost``), so a crashed or force-deleted
    pod's call ends within a watch event instead of at the reaper's next pass (which waits
    ``session_reaper_grace_seconds`` and stays as the backstop). Every Gateway replica sees
    the event; :func:`finish_session` lets exactly one of them finish the session.
    """
    session = await ctx.sessions.get_session(pod.session_id)
    if session is None or session.status != "active":
        return False
    if session.podName != pod.name or session.namespace != pod.namespace:
        return False
    closed = await finish_session(
        ctx,
        session,
        status="error",
        exit_reason=f"pod_{reason}",
        delete_livekit_room=True,
    )
    if closed is not None:
        logger.warning(
            "Ended session %s: its pod %s/%s was %s mid-call",
            session.sessionId,
            pod.namespace,
            pod.name,
            reason,
        )
    return closed is not None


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
    # snapshot for pod release, retry queuing, room cleanup, metrics, and webhooks.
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
    # A failed release is retried by the reaper (release_stale_session_pods).
    await step("pod release", release_session_pod(ctx, effective, force_recycle=force_recycle))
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
