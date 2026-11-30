"""Gateway pod claims, session-end pod release and the orphaned-session reaper."""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from voiceplane_common.constants import (
    PodState,
    ReusePolicy,
)
from voiceplane_common.crd import (
    ScalingSpec,
    VoiceAgentSpec,
)
from voiceplane_common.models import PodSummary, SessionRecordResponse
from voiceplane_gateway.main import reap_orphaned_sessions_once
from voiceplane_gateway.session_lifecycle import (
    finish_session,
    release_session_pod,
    release_stale_session_pods,
)
from voiceplane_gateway.transports.livekit import livekit_room_lock_key

# ---------- claim never succeeds on an unpatched or vanished pod ----------
# (Now: the claim is one conditional patch on the pod; see docs/design/pool-state-in-kubernetes.md.)


async def test_claim_skips_a_vanished_warm_pod_and_takes_next(k8s, make_pool) -> None:
    from voiceplane_common.crd import VoiceAgentSpec, compute_revision

    spec = VoiceAgentSpec(image="img:1")
    rev = compute_revision(spec)
    ns, agent = "voiceplane-agents", "bot"
    await k8s.upsert_agent(agent, spec, namespace=ns)
    k8s.add_pod(ns, "bot-ghost", agent=agent, revision=rev)
    k8s.add_pod(ns, "bot-live", agent=agent, revision=rev)
    pool = await make_pool()
    k8s.gone_pods.add("bot-ghost")  # deleted behind the cache's back: the patch gets a 404
    claimed = await pool.claim_pod(ns, agent, spec, "sess-1")
    assert claimed.pod_name == "bot-live"
    assert k8s.pod_labels(ns, "bot-live")["voiceplane.io/session-id"] == "sess-1"


async def test_claim_with_unknown_outcome_is_decided_by_reading_the_pod(k8s, make_pool) -> None:
    from unittest.mock import AsyncMock

    from kubernetes_asyncio.client.exceptions import ApiException
    from voiceplane_common.crd import VoiceAgentSpec, compute_revision

    spec = VoiceAgentSpec(image="img:1")
    rev = compute_revision(spec)
    ns, agent = "voiceplane-agents", "bot"
    k8s.add_pod(ns, "bot-1", agent=agent, revision=rev)
    pool = await make_pool()
    candidate = pool.cache.get(ns, "bot-1")

    # The patch never reached the server: the pod stays WARM and nothing is claimed.
    real_patch = k8s.json_patch_pod
    k8s.json_patch_pod = AsyncMock(side_effect=ApiException(status=429))
    assert await pool._claim_one(candidate, "sess-1") is None
    assert k8s.pod_labels(ns, "bot-1")["voiceplane.io/state"] == "warm"

    # The patch was applied but the response was lost: reading back finds our session.
    async def applied_then_lost(name, namespace, ops):
        await real_patch(name, namespace, ops)
        raise TimeoutError("response lost")

    k8s.json_patch_pod = applied_then_lost
    claimed = await pool._claim_one(candidate, "sess-1")
    assert claimed is not None and claimed.session_id == "sess-1"


async def test_json_patch_pod_maps_api_errors() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from kubernetes_asyncio.client.exceptions import ApiException
    from voiceplane_gateway.k8s_client import K8sControlPlane, PodPatchRejected

    cp = K8sControlPlane.__new__(K8sControlPlane)
    cp.default_namespace = "ns"
    cp._core = MagicMock()
    cp._custom = MagicMock()
    cp.connected = True
    cp._core.patch_namespaced_pod = AsyncMock(side_effect=ApiException(status=404))
    assert await cp.json_patch_pod("p", "ns", []) is None

    lost = ApiException(status=422)
    lost.body = (
        '{"message": "testing value /metadata/labels/voiceplane.io~1state failed: test failed"}'
    )
    cp._core.patch_namespaced_pod = AsyncMock(side_effect=lost)
    with pytest.raises(PodPatchRejected) as rejected:
        await cp.json_patch_pod("p", "ns", [])
    assert rejected.value.lost_race is True

    broken = ApiException(status=422)
    broken.body = '{"message": "add operation does not apply: doc is missing path"}'
    cp._core.patch_namespaced_pod = AsyncMock(side_effect=broken)
    with pytest.raises(PodPatchRejected) as rejected:
        await cp.json_patch_pod("p", "ns", [])
    assert rejected.value.lost_race is False

    cp._core.patch_namespaced_pod = AsyncMock(side_effect=ApiException(status=500))
    with pytest.raises(ApiException):
        await cp.json_patch_pod("p", "ns", [])


# ---------- finish_session isolates steps; the reaper retries a failed release ----------


async def test_failed_release_does_not_stop_the_other_steps(redis) -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from voiceplane_gateway.session_lifecycle import finish_session

    session = SimpleNamespace(
        sessionId="s1",
        namespace="ns",
        agentName="bot",
        podName="bot-1",
        revision="r1",
        transport="websocket",
        metadata={},
    )
    sessions = SimpleNamespace(
        complete_session=AsyncMock(return_value=SimpleNamespace(durationMs=10))
    )
    pool = SimpleNamespace(release_pod=AsyncMock(side_effect=RuntimeError("api blip")))
    k8s = SimpleNamespace(connected=False)
    ctx = SimpleNamespace(redis=redis, sessions=sessions, pool=pool, k8s=k8s)
    await redis.set("voiceplane:runner-token:s1", "x")
    import voiceplane_gateway.session_lifecycle as lifecycle

    lifecycle_emit = AsyncMock()
    orig = lifecycle.emit_event
    lifecycle.emit_event = lifecycle_emit  # type: ignore[assignment]
    try:
        out = await finish_session(ctx, session, status="completed", exit_reason=None)  # type: ignore[arg-type]
    finally:
        lifecycle.emit_event = orig  # type: ignore[assignment]
    assert out is not None
    pool.release_pod.assert_awaited_once()
    # Nothing is queued in Redis: the pod still carries the finished session's label, and the
    # reaper's release_stale_session_pods pass releases it (tested in test_pool_state_*).
    assert await redis.keys("voiceplane:release-retry*") == []
    assert not await redis.exists("voiceplane:runner-token:s1")
    lifecycle_emit.assert_awaited_once()


# ---------- a stale release is a no-op; the reaper releases a pod a failed release left ----


async def test_duplicate_or_stale_release_never_touches_someone_elses_pod(k8s, make_pool) -> None:
    ns, agent, rev = "acme", "bot", "rev1"
    k8s.add_pod(ns, "warm-pod", agent=agent, revision=rev)
    k8s.add_pod(
        ns, "busy-pod", agent=agent, revision=rev, state=PodState.ACTIVE, session_id="sess-b"
    )
    pool = await make_pool()
    for pod in ("warm-pod", "busy-pod"):
        released = await pool.release_pod(
            session_id="stale-sess",
            namespace=ns,
            agent=agent,
            pod_name=pod,
            revision=rev,
            reuse_policy=ReusePolicy.NEVER,
        )
        assert released is False, pod
    assert k8s.pod_labels(ns, "warm-pod")["voiceplane.io/state"] == PodState.WARM.value
    assert k8s.pod_labels(ns, "busy-pod")["voiceplane.io/session-id"] == "sess-b"
    # The owner itself releases it; a repeat of that release is then a no-op.
    assert await pool.release_pod("sess-b", ns, agent, "busy-pod", rev) is True
    assert k8s.pod_labels(ns, "busy-pod")["voiceplane.io/state"] == PodState.TERMINATED.value
    assert "voiceplane.io/session-id" not in k8s.pod_labels(ns, "busy-pod")
    assert await pool.release_pod("sess-b", ns, agent, "busy-pod", rev) is False


async def test_reaper_releases_a_pod_still_labelled_with_a_finished_session(
    redis, k8s, make_pool, tmp_path: Path
) -> None:
    from voiceplane_gateway.db import SessionStore

    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'retry.db'}")
    await store.init_db()
    try:
        ns, agent, rev = "acme", "bot", "rev1"
        for sid, pod in (("s-orphan", "pod-orphan"), ("s-live", "pod-live")):
            await store.create_session(
                session_id=sid,
                agent_name=agent,
                namespace=ns,
                pod_name=pod,
                revision=rev,
                transport="websocket",
            )
            k8s.add_pod(ns, pod, agent=agent, revision=rev, state=PodState.ACTIVE, session_id=sid)
            k8s.update_pod(
                ns,
                pod,
                lambda raw: raw["metadata"]["annotations"].update(
                    {"voiceplane.io/session-started-at": str(time.time() - 600)}
                ),
            )
        # The release after this failed (API blip), so the pod still carries the session.
        await store.complete_session("s-orphan", status="error", exit_reason="crash")
        pool = await make_pool()
        ctx = SimpleNamespace(redis=redis, k8s=k8s, pool=pool, sessions=store)
        assert await release_stale_session_pods(ctx, grace_seconds=90) == 1  # type: ignore[arg-type]
        assert k8s.pod_labels(ns, "pod-orphan")["voiceplane.io/state"] == "terminated"
        assert k8s.pod_labels(ns, "pod-live")["voiceplane.io/state"] == "active"
        await k8s.settle()
        assert await release_stale_session_pods(ctx, grace_seconds=90) == 0  # type: ignore[arg-type]
    finally:
        await store.close()


# ---------- reaper stop_runner, force ReusePolicy.NEVER, use updated record ----------


async def test_reaper_stops_timed_out_runner_and_forces_recycle_and_uses_updated(
    redis, k8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. release_session_pod forces ReusePolicy.NEVER when status != "completed"
    await k8s.upsert_agent(
        "cool-bot",
        VoiceAgentSpec(
            image="repo/bot:v1",
            scaling=ScalingSpec(reusePolicy=ReusePolicy.COOLDOWN, cooldownSeconds=300),
        ),
        namespace="acme",
    )
    pool = SimpleNamespace(release_pod=AsyncMock(return_value=True))
    ctx = SimpleNamespace(redis=redis, k8s=k8s, pool=pool)
    timed_out = SessionRecordResponse(
        sessionId="s-to",
        agentName="cool-bot",
        namespace="acme",
        podName="cool-pod-1",
        revision="r1",
        transport="websocket",
        status="timeout",
        startedAt=datetime.now(UTC) - timedelta(hours=2),
    )
    await release_session_pod(ctx, timed_out)  # type: ignore[arg-type]
    assert pool.release_pod.await_args.kwargs["reuse_policy"] == ReusePolicy.NEVER

    # 2. finish_session uses `updated` returned by complete_session (not stale `session`)
    stale = SessionRecordResponse(
        sessionId="s-stale",
        agentName="cool-bot",
        namespace="acme",
        podName="old-pod",
        revision="old-rev",
        transport="livekit",
        status="active",
        startedAt=datetime.now(UTC) - timedelta(seconds=30),
        metadata={},
    )
    fresh = stale.model_copy(
        update={
            "podName": "fresh-pod",
            "revision": "fresh-rev",
            "status": "timeout",
            "durationMs": 30_000,
            "metadata": {"roomName": "acme_fresh-room"},
        }
    )
    await redis.set(livekit_room_lock_key("acme_fresh-room"), "s-stale")
    pool2 = SimpleNamespace(
        release_pod=AsyncMock(return_value=True),
        get_session_pod=AsyncMock(return_value=None),
    )
    sessions_mock = SimpleNamespace(complete_session=AsyncMock(return_value=fresh))
    ctx2 = SimpleNamespace(redis=redis, k8s=k8s, pool=pool2, sessions=sessions_mock)
    monkeypatch.setattr("voiceplane_gateway.session_lifecycle.emit_event", AsyncMock())
    out = await finish_session(ctx2, stale, status="timeout", exit_reason="max_dur")  # type: ignore[arg-type]
    assert out is fresh
    assert pool2.release_pod.await_args.kwargs["pod_name"] == "fresh-pod"
    assert pool2.release_pod.await_args.kwargs["revision"] == "fresh-rev"
    assert pool2.release_pod.await_args.kwargs["reuse_policy"] == ReusePolicy.NEVER
    assert not await redis.exists(livekit_room_lock_key("acme_fresh-room"))

    # 2b. Unacknowledged /stop on status="cancelled" also forces ReusePolicy.NEVER
    cancelled = stale.model_copy(update={"status": "cancelled", "durationMs": 5000})
    pool3 = SimpleNamespace(
        release_pod=AsyncMock(return_value=True),
        get_session_pod=AsyncMock(
            return_value=SimpleNamespace(
                namespace="acme", pod_name="old-pod", base_url="http://127.0.0.1:9999"
            )
        ),
    )
    monkeypatch.setattr(
        "voiceplane_gateway.session_lifecycle.post_runner_stop", AsyncMock(return_value=False)
    )
    ctx3 = SimpleNamespace(
        redis=redis,
        k8s=k8s,
        pool=pool3,
        sessions=SimpleNamespace(complete_session=AsyncMock(return_value=cancelled)),
    )
    await finish_session(ctx3, stale, status="cancelled", exit_reason="stop", stop_runner=True)  # type: ignore[arg-type]
    assert pool3.release_pod.await_args.kwargs["reuse_policy"] == ReusePolicy.NEVER

    # 3. reap_orphaned_sessions_once sets stop_runner=True ONLY for maxDurationExceeded
    old_start = datetime.now(UTC) - timedelta(seconds=900)
    s_timeout = SessionRecordResponse(
        sessionId="s-maxdur",
        agentName="cool-bot",
        namespace="acme",
        podName="pod-still-running",
        revision="r1",
        transport="websocket",
        status="active",
        startedAt=old_start,
        metadata={"maxDurationSeconds": 60},
    )
    s_missing = SessionRecordResponse(
        sessionId="s-missing",
        agentName="cool-bot",
        namespace="acme",
        podName="pod-gone",
        revision="r1",
        transport="websocket",
        status="active",
        startedAt=old_start,
        metadata={"maxDurationSeconds": 3600},
    )
    k8s.pods["pod-still-running"] = PodSummary(
        name="pod-still-running",
        namespace="acme",
        agentName="cool-bot",
        revision="r1",
        state=PodState.ACTIVE.value,
        podIp="10.0.0.9",
        ready=True,
        phase="Running",
    )
    reaper_calls: list[tuple[str, str, bool]] = []

    async def _fake_finish(_ctx, sess, *, status, exit_reason, stop_runner=False, **_kw):  # noqa: ANN001
        reaper_calls.append((sess.sessionId, status, stop_runner))
        return sess

    monkeypatch.setattr("voiceplane_gateway.main.finish_session", _fake_finish)
    reaper_ctx = SimpleNamespace(
        settings=SimpleNamespace(session_reaper_grace_seconds=10),
        sessions=SimpleNamespace(
            list_active_sessions=AsyncMock(return_value=[s_timeout, s_missing])
        ),
        k8s=k8s,
    )
    count = await reap_orphaned_sessions_once(reaper_ctx)  # type: ignore[arg-type]
    assert count == 2
    assert ("s-maxdur", "timeout", True) in reaper_calls
    assert ("s-missing", "error", False) in reaper_calls
