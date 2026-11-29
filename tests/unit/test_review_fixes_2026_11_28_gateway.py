"""Regression tests for Gateway findings in docs/review-findings-2026-11-28.md."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import jwt
import pytest
from fastapi import HTTPException
from kubernetes_asyncio import client as k8s_client_models
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_common.constants import (
    LABEL_AGENT,
    LABEL_MANAGED_BY,
    LABEL_SECRET_TYPE,
    MANAGED_BY_VALUE,
    PodState,
    ReusePolicy,
    canary_code_configmap_name,
)
from voiceplane_common.crd import (
    CanarySpec,
    ScalingSpec,
    SessionSpec,
    VoiceAgentSpec,
    compute_canary_revision,
    compute_revision,
)
from voiceplane_common.models import PodSummary, SessionRecordResponse
from voiceplane_common.state import (
    agent_active_set_key,
    pod_meta_key,
    pod_owner_key,
    warm_pool_key,
)
from voiceplane_gateway.auth_service import Principal, can_manage_scoped_resource
from voiceplane_gateway.k8s_client import AgentSpecConflictError, K8sControlPlane
from voiceplane_gateway.main import (
    reap_orphaned_sessions_once,
    run_org_usage_reconcile_once,
)
from voiceplane_gateway.org_quota import (
    ensure_seeded,
    org_active_sessions_key,
    reserve_org_session,
)
from voiceplane_gateway.pool_manager import PoolManager
from voiceplane_gateway.routes.private import _parse_session_cursor
from voiceplane_gateway.routes.public import (
    _enforce_org_session_quotas,
    _select_release_track,
    websocket_session_proxy,
    websocket_telephony_proxy,
)
from voiceplane_gateway.session_lifecycle import (
    RELEASE_RETRY_KEY,
    finish_session,
    release_session_pod,
    retry_pending_releases,
)
from voiceplane_gateway.transports import websocket as ws_transport
from voiceplane_gateway.transports.daily import DailyProvisioner, resolve_agent_daily_provisioner
from voiceplane_gateway.transports.livekit import livekit_room_lock_key

_TEST_SETTINGS = {
    "auth_mode": "enforced",
    "jwt_secret": "gw-review-jwt-secret-32-chars-min!!",
    "session_token_secret": "gw-review-sess-secret-32-chars-min!",
    "internal_auth_secret": "gw-review-int-secret-32-chars-min!!",
    "admin_email": "sysadmin@voiceplane.local",
    "admin_password": "StrongAdminPassword123!",
}


# ---------- CRIT-1: empty-scope users & API keys restricted to system_admin / *-admin ----------


def test_crit1_can_manage_scoped_resource_rejects_empty_scope_for_non_wildcard_and_non_admin() -> (
    None
):
    tenant_admin = Principal(
        subject="u1",
        email="ta@b.example",
        name="TA",
        role="admin",
        auth_type="jwt",
        allowed_namespaces=["org-b"],
    )
    wildcard_operator = Principal(
        subject="u2",
        email="wo@example",
        name="WO",
        role="operator",
        auth_type="jwt",
        allowed_namespaces=["*"],
    )
    wildcard_admin = Principal(
        subject="u3",
        email="wa@example",
        name="WA",
        role="admin",
        auth_type="jwt",
        allowed_namespaces=["*"],
    )
    sys_admin = Principal(
        subject="u4",
        email="sa@example",
        name="SA",
        role="system_admin",
        auth_type="jwt",
        allowed_namespaces=["*"],
    )

    assert can_manage_scoped_resource(tenant_admin, "operator", []) is False
    assert can_manage_scoped_resource(tenant_admin, "admin", []) is False
    assert can_manage_scoped_resource(wildcard_operator, "operator", []) is False
    assert can_manage_scoped_resource(wildcard_admin, "operator", []) is True
    assert can_manage_scoped_resource(sys_admin, "admin", []) is True


async def test_crit1_api_blocks_cross_tenant_takeover_and_key_leak_of_empty_scope_records(
    gateway_app, asgi_client, login
) -> None:
    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        sys_hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")
        org_a = (
            await client.post(
                "/v1/projects",
                json={"name": "org-a", "namespace": "org-a"},
                headers=sys_hdrs,
            )
        ).json()
        await client.post(
            "/v1/projects",
            json={"name": "org-b", "namespace": "org-b"},
            headers=sys_hdrs,
        )

        # Create victim user + API key in org-a
        victim = (
            await client.post(
                "/v1/admin/users",
                json={
                    "email": "victim@org-a.example",
                    "name": "Victim",
                    "role": "operator",
                    "password": "VictimPassword123!",
                    "allowedNamespaces": ["org-a"],
                },
                headers=sys_hdrs,
            )
        ).json()
        victim_key = (
            await client.post(
                "/v1/api-keys",
                json={
                    "name": "victim-secret-key",
                    "keyType": "public",
                    "role": "operator",
                    "allowedNamespaces": ["org-a"],
                },
                headers=sys_hdrs,
            )
        ).json()

        # Create tenant admin and tenant viewer in org-b
        await client.post(
            "/v1/admin/users",
            json={
                "email": "admin@org-b.example",
                "name": "OrgBAdmin",
                "role": "admin",
                "password": "OrgBAdminPassword123!",
                "allowedNamespaces": ["org-b"],
            },
            headers=sys_hdrs,
        )
        await client.post(
            "/v1/admin/users",
            json={
                "email": "viewer@org-b.example",
                "name": "OrgBViewer",
                "role": "viewer",
                "password": "OrgBViewerPassword123!",
                "allowedNamespaces": ["org-b"],
            },
            headers=sys_hdrs,
        )

        # Delete org-a -> victim and victim_key now have allowedNamespaces == []
        del_proj = await client.delete(f"/v1/projects/{org_a['id']}", headers=sys_hdrs)
        assert del_proj.status_code == 200

        b_admin_hdrs = await login(client, "admin@org-b.example", "OrgBAdminPassword123!")
        b_viewer_hdrs = await login(client, "viewer@org-b.example", "OrgBViewerPassword123!")

        # Org-b admin must NOT list, modify, or delete empty-scope victim user
        users_res = await client.get("/v1/admin/users", headers=b_admin_hdrs)
        assert users_res.status_code == 200
        assert victim["id"] not in {u["id"] for u in users_res.json()}

        patch_res = await client.patch(
            f"/v1/admin/users/{victim['id']}",
            json={"password": "HijackedPassword123!", "allowedNamespaces": ["org-b"]},
            headers=b_admin_hdrs,
        )
        assert patch_res.status_code == 403

        del_user_res = await client.delete(f"/v1/admin/users/{victim['id']}", headers=b_admin_hdrs)
        assert del_user_res.status_code == 403

        # Org-b viewer and admin must NOT see victim's empty-scope revoked API key
        for hdrs in (b_viewer_hdrs, b_admin_hdrs):
            keys_res = await client.get("/v1/api-keys?includeRevoked=true", headers=hdrs)
            assert keys_res.status_code == 200
            assert victim_key["id"] not in {k["id"] for k in keys_res.json()}

        # system_admin still lists and manages empty-scope records
        sys_users = await client.get("/v1/admin/users", headers=sys_hdrs)
        assert victim["id"] in {u["id"] for u in sys_users.json()}
        sys_keys = await client.get("/v1/api-keys?includeRevoked=true", headers=sys_hdrs)
        assert victim_key["id"] in {k["id"] for k in sys_keys.json()}


# ---------- H-4 & H-5: drain file cleanup on startup, fast draining /readyz, None retry ----------


async def test_h4_h5_lifespan_clears_stale_drain_file_and_readyz_short_circuits_when_draining(
    tmp_path: Path, gateway_app, asgi_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import voiceplane_gateway.drain as drain_mod

    marker = tmp_path / "draining"
    monkeypatch.setattr(drain_mod, "DRAIN_FILE", marker)
    # Simulate a leftover /tmp drain marker from a previous probe-restarted container (H-4)
    marker.write_text("stale", encoding="utf-8")
    assert marker.exists()

    app = gateway_app(auth_mode="optional", dashboard_dist_dir=str(tmp_path / "no-dist"))
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        assert not marker.exists()
        ok = await client.get("/readyz")
        assert ok.status_code == 200
        assert ok.json()["status"] == "ready"

        # H-5: while draining, /readyz must NOT wait on slow/hanging Redis or Postgres pings
        async def _hang():
            await asyncio.sleep(30)

        app.state.ctx.redis.ping = _hang
        app.state.ctx.sessions.ping = _hang
        drain_mod.mark_draining()

        t0 = time.monotonic()
        draining_res = await client.get("/readyz")
        elapsed = time.monotonic() - t0
        assert draining_res.status_code == 503
        assert draining_res.json()["status"] == "draining"
        assert draining_res.json()["activeWebsockets"] == 0
        assert elapsed < 0.5


def test_h5_drain_keeps_waiting_when_readyz_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import voiceplane_gateway.drain as drain_mod

    monkeypatch.setattr(drain_mod, "DRAIN_FILE", tmp_path / "draining")
    monkeypatch.setattr(drain_mod, "_ENDPOINT_PROPAGATION_SECONDS", 0.0)

    # Transient None (timeout/blip) must NOT cause drain() to exit early!
    polls = iter([2, None, None, 1, 0])
    seen = 0

    def _fake_active(_url: str) -> int | None:
        nonlocal seen
        seen += 1
        return next(polls)

    monkeypatch.setattr(drain_mod, "_active_websockets", _fake_active)
    assert (
        drain_mod.drain(budget_seconds=5.0, url="http://127.0.0.1:8000/readyz", poll_seconds=0.0)
        == 0
    )
    assert seen == 5

    # Persistent None waits until budget_seconds expires instead of exiting immediately
    monkeypatch.setattr(drain_mod, "_active_websockets", lambda _url: None)
    t0 = time.monotonic()
    res = drain_mod.drain(
        budget_seconds=0.05, url="http://127.0.0.1:8000/readyz", poll_seconds=0.01
    )
    assert res == 0
    assert time.monotonic() - t0 >= 0.04


# ---------- H-6: RELEASE_POD_LUA unowned no-op & recycle_if_unowned ----------


async def test_h6_duplicate_release_does_not_kill_warm_pod_and_recycle_if_unowned_works(
    redis, k8s, register_warm_pod
) -> None:
    ns, agent, rev, pod = "acme", "bot", "rev1", "bot-pod-1"
    await register_warm_pod(ns, agent, rev, pod, current=True)
    k8s.pods[pod] = PodSummary(
        name=pod,
        namespace=ns,
        agentName=agent,
        revision=rev,
        state=PodState.WARM.value,
        podIp="10.0.0.2",
        ready=True,
        phase="Running",
    )
    pool = PoolManager(redis=redis, k8s=k8s)

    # Pod is WARM (no owner, not in active_set): duplicate release_pod must return False & leave it
    released = await pool.release_pod(
        session_id="stale-sess",
        namespace=ns,
        agent=agent,
        pod_name=pod,
        revision=rev,
        reuse_policy=ReusePolicy.NEVER,
    )
    assert released is False
    assert k8s.pods[pod].state == PodState.WARM.value
    assert await redis.exists(pod_meta_key(ns, pod))
    assert await redis.sismember(warm_pool_key(ns, agent, rev), pod)

    # recycle_if_unowned must also refuse to terminate a pod that is in warm_pool_key
    assert await pool.recycle_if_unowned(ns, pod, agent=agent, revision=rev) is False
    assert k8s.pods[pod].state == PodState.WARM.value

    # Now simulate a pod whose Redis release cleared owner/active_set, NOT in warm_pool_key,
    # STILL labelled ACTIVE in K8s, and STILL having a stale pod_meta_key (H-6 bug #3)
    await redis.srem(warm_pool_key(ns, agent, rev), pod)
    k8s.pods[pod].state = PodState.ACTIVE.value
    assert await redis.exists(pod_meta_key(ns, pod))

    recycled = await pool.recycle_if_unowned(ns, pod, agent=agent, revision=rev)
    assert recycled is True
    assert not await redis.exists(pod_meta_key(ns, pod))
    assert k8s.pods[pod].state == PodState.TERMINATED.value

    # If a pod is still owned OR in active_set, recycle_if_unowned returns False
    k8s.pods[pod].state = PodState.ACTIVE.value
    await redis.set(pod_owner_key(ns, pod), "sess-c")
    assert await pool.recycle_if_unowned(ns, pod, agent=agent, revision=rev) is False
    await redis.delete(pod_owner_key(ns, pod))
    await redis.sadd(agent_active_set_key(ns, agent), pod)
    assert await pool.recycle_if_unowned(ns, pod, agent=agent, revision=rev) is False
    await redis.srem(agent_active_set_key(ns, agent), pod)

    # If K8s state is already WARM (even if not in warm_pool_key), recycle_if_unowned leaves it
    k8s.pods[pod].state = PodState.WARM.value
    assert await pool.recycle_if_unowned(ns, pod, agent=agent, revision=rev) is False
    assert k8s.pods[pod].state == PodState.WARM.value


async def test_h6_retry_pending_releases_recycles_orphaned_pod_with_lingering_meta(
    redis, k8s, tmp_path: Path
) -> None:
    from voiceplane_gateway.db import SessionStore

    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'retry.db'}")
    await store.init_db()
    try:
        ns, agent, rev, pod = "acme", "bot", "rev1", "bot-pod-orphan"
        await store.create_session(
            session_id="s-orphan",
            agent_name=agent,
            namespace=ns,
            pod_name=pod,
            revision=rev,
            transport="websocket",
        )
        await store.complete_session("s-orphan", status="error", exit_reason="crash")
        k8s.pods[pod] = PodSummary(
            name=pod,
            namespace=ns,
            agentName=agent,
            revision=rev,
            state=PodState.ACTIVE.value,
            podIp="10.0.0.3",
            ready=True,
            phase="Running",
        )
        # Lingering pod_meta_key with no owner and not in warm_pool_key
        await redis.set(
            pod_meta_key(ns, pod), json.dumps({"podName": pod, "agentName": agent, "revision": rev})
        )
        await redis.hset(
            RELEASE_RETRY_KEY,
            "s-orphan",
            json.dumps(
                {
                    "sessionId": "s-orphan",
                    "namespace": ns,
                    "agentName": agent,
                    "podName": pod,
                    "revision": rev,
                }
            ),
        )
        pool = PoolManager(redis=redis, k8s=k8s)
        ctx = SimpleNamespace(redis=redis, k8s=k8s, pool=pool, sessions=store)
        done = await retry_pending_releases(ctx)  # type: ignore[arg-type]
        assert done == 1
        assert not await redis.hexists(RELEASE_RETRY_KEY, "s-orphan")
        assert not await redis.exists(pod_meta_key(ns, pod))
        assert k8s.pods[pod].state == PodState.TERMINATED.value
    finally:
        await store.close()


# ---------- H-8: reaper stop_runner, force ReusePolicy.NEVER, use updated record ----------


async def test_h8_reaper_stops_timed_out_runner_and_forces_recycle_and_uses_updated(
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
    pool = SimpleNamespace(release_pod=AsyncMock(return_value=True), recycle_if_unowned=AsyncMock())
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


# ---------- H-11 (gateway side): image-less --bot-file deploys & canaries ----------


async def test_h11_imageless_bot_code_upsert_and_canary_succeed(
    gateway_app, asgi_client, login
) -> None:
    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")

        # Upsert with empty image + valid botCode -> substitutes default_runner_image
        res = await client.post(
            "/v1/agents",
            json={"name": "inline-bot", "spec": {"image": ""}, "botCode": "x = 1\n"},
            headers=hdrs,
        )
        assert res.status_code == 200, res.text
        assert res.json()["spec"]["image"] == app.state.ctx.settings.default_runner_image

        # Canary with empty image + valid botCode -> substitutes default_runner_image
        can = await client.put(
            "/v1/agents/inline-bot/canary",
            json={"weight": 25, "spec": {"image": ""}, "botCode": "x = 2\n"},
            headers=hdrs,
        )
        assert can.status_code == 200, can.text
        assert can.json()["spec"]["canary"]["image"] == app.state.ctx.settings.default_runner_image

        # Empty image WITHOUT botCode is still rejected with HTTP 422
        bad = await client.post(
            "/v1/agents",
            json={"name": "no-image-bot", "spec": {"image": ""}},
            headers=hdrs,
        )
        assert bad.status_code == 422


# ---------- M-2: canary ConfigMap deleted ONLY after upsert_agent succeeds ----------


async def test_m2_canary_configmap_kept_when_upsert_agent_conflicts(
    gateway_app, asgi_client, login, k8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")
        dep = await client.post(
            "/v1/agents",
            json={
                "name": "cm-bot",
                "spec": {"image": "repo/bot:v1"},
                "botCode": "v = 1\n",
            },
            headers=hdrs,
        )
        assert dep.status_code == 200
        first_rev = dep.json()["revision"]

        can = await client.put(
            "/v1/agents/cm-bot/canary",
            json={"weight": 50, "spec": {"image": "repo/bot:v2"}, "botCode": "v = 2\n"},
            headers=hdrs,
        )
        assert can.status_code == 200
        cm_key = ("voiceplane-agents", canary_code_configmap_name("cm-bot"))
        assert cm_key in k8s.configmaps

        orig_upsert = k8s.upsert_agent
        conflict = AsyncMock(side_effect=AgentSpecConflictError("generation mismatch"))

        # 1. Promote conflict -> canary CM must remain intact
        monkeypatch.setattr(k8s, "upsert_agent", conflict)
        r_prom = await client.post("/v1/agents/cm-bot/canary/promote", headers=hdrs)
        assert r_prom.status_code == 409
        assert cm_key in k8s.configmaps

        # 2. Rollback conflict -> canary CM must remain intact
        r_rb = await client.post(
            "/v1/agents/cm-bot/rollback", json={"revision": first_rev}, headers=hdrs
        )
        assert r_rb.status_code == 409
        assert cm_key in k8s.configmaps

        # 3. Weight-0 abort conflict -> canary CM must remain intact
        r_ab = await client.put("/v1/agents/cm-bot/canary", json={"weight": 0}, headers=hdrs)
        assert r_ab.status_code == 409
        assert cm_key in k8s.configmaps

        # Once upsert_agent succeeds, weight-0 abort deletes the canary CM
        monkeypatch.setattr(k8s, "upsert_agent", orig_upsert)
        r_ab_ok = await client.put("/v1/agents/cm-bot/canary", json={"weight": 0}, headers=hdrs)
        assert r_ab_ok.status_code == 200
        assert cm_key not in k8s.configmaps


# ---------- M-4 (gateway scheduling): usage reconcile runs even with retention=0 ----------


async def test_m4_usage_reconcile_task_starts_when_all_retention_settings_are_zero(
    gateway_app, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = gateway_app(
        **_TEST_SETTINGS,
        session_event_retention_days=0,
        webhook_delivery_retention_days=0,
        session_retention_days=0,
        audit_log_retention_days=0,
        agent_revision_retention_count=0,
    )
    async with app.router.lifespan_context(app):
        names = {t.get_name() for t in asyncio.all_tasks()}
        assert "voiceplane-usage-reconcile" in names
        assert "voiceplane-retention-sweep" not in names

        called_with: list[int | None] = []

        async def _rec(*, session_retention_days=None, **_kw):  # noqa: ANN001
            called_with.append(session_retention_days)
            return 0

        monkeypatch.setattr(app.state.ctx.sessions, "reconcile_org_usage", _rec)
        await run_org_usage_reconcile_once(app.state.ctx)
        assert called_with == [0]


# ---------- M-5 & M-6: org_quota monotonic TTL & skip DB query when already seeded ----------


async def test_m5_org_quota_ttl_never_shrinks_and_always_extends(redis) -> None:
    ns = "acme"
    key = org_active_sessions_key(ns)

    # Start a 4-hour session -> TTL ~ 14460s
    granted, _ = await reserve_org_session(
        redis, ns, "long-sess", limit=10, db_active=0, ttl_seconds=14400
    )
    assert granted is True
    long_ttl = await redis.ttl(key)
    assert long_ttl > 14000

    # Short 60s session must NOT shrink the org-wide key's TTL!
    granted2, _ = await reserve_org_session(
        redis, ns, "short-sess", limit=10, db_active=1, ttl_seconds=60
    )
    assert granted2 is True
    after_short_ttl = await redis.ttl(key)
    assert after_short_ttl > 14000

    # Starting with a 60s session and then a 3600s session DOES extend TTL
    ns2 = "beta"
    key2 = org_active_sessions_key(ns2)
    await ensure_seeded(redis, ns2, ["seed-1"], ttl_seconds=60)
    short_ttl = await redis.ttl(key2)
    assert 60 <= short_ttl <= 200
    await reserve_org_session(redis, ns2, "longer", limit=10, db_active=1, ttl_seconds=3600)
    assert await redis.ttl(key2) > 3500


async def test_m6_enforce_org_session_quotas_skips_db_list_sessions_when_seeded(redis) -> None:
    ns = "acme"
    await ensure_seeded(redis, ns, ["existing-1"], ttl_seconds=600)

    list_sessions_mock = AsyncMock(return_value=[])
    quota = SimpleNamespace(
        max_concurrent_sessions=5,
        max_monthly_sessions=None,
        max_monthly_minutes=None,
    )
    usage = SimpleNamespace(
        activeSessions=1, monthlySessions=1, monthlyMinutes=0.0, month="2026-11"
    )
    ctx = SimpleNamespace(
        redis=redis,
        sessions=SimpleNamespace(
            get_org_quota=AsyncMock(return_value=quota),
            compute_org_usage=AsyncMock(return_value=usage),
            list_sessions=list_sessions_mock,
        ),
    )

    await _enforce_org_session_quotas(ctx, ns, session_id="new-sess-2", reservation_ttl=600)  # type: ignore[arg-type]
    # Redis set already existed -> DB list_sessions must NOT be queried!
    list_sessions_mock.assert_not_awaited()


# ---------- M-7 & L-3: k8s_client fresh create body on 404 fallback & scale_agent cache ----------


async def test_m7_upsert_code_cm_secret_and_pull_secret_reset_rv_and_data_on_404_fallback() -> None:
    cp = K8sControlPlane(default_namespace="acme")
    cp.connected = True

    # 1. ConfigMap: attempt 1 reads existing (rv=42) -> replace 409; attempt 2 reads 404 -> create
    cm_existing = k8s_client_models.V1ConfigMap(
        metadata=k8s_client_models.V1ObjectMeta(
            name="voiceplane-code-bot",
            namespace="acme",
            resource_version="42",
            labels={LABEL_MANAGED_BY: MANAGED_BY_VALUE, LABEL_AGENT: "bot", "old": "lbl"},
            annotations={"stale": "ann"},
        ),
        data={"bot.py": "old"},
    )
    cm_create_bodies: list[k8s_client_models.V1ConfigMap] = []

    core = SimpleNamespace(
        read_namespaced_config_map=AsyncMock(side_effect=[cm_existing, ApiException(status=404)]),
        replace_namespaced_config_map=AsyncMock(side_effect=ApiException(status=409)),
        create_namespaced_config_map=AsyncMock(
            side_effect=lambda namespace, body: cm_create_bodies.append(body) or body
        ),
    )
    cp._core = core  # noqa: SLF001
    cp._custom = SimpleNamespace()  # noqa: SLF001

    await cp.upsert_agent_code_configmap("bot", "print(1)\n", namespace="acme")
    assert len(cm_create_bodies) == 1
    assert cm_create_bodies[0].metadata.resource_version is None
    assert "old" not in (cm_create_bodies[0].metadata.labels or {})

    # 2. Secret set: attempt 1 merges old key + sets rv=99 -> 409; attempt 2 404 -> create is clean
    sec_existing = k8s_client_models.V1Secret(
        metadata=k8s_client_models.V1ObjectMeta(
            name="my-sec",
            namespace="acme",
            resource_version="99",
            labels={LABEL_MANAGED_BY: MANAGED_BY_VALUE, LABEL_SECRET_TYPE: "secret-set"},
        ),
        type="Opaque",
        data={"STALE_KEY": base64.b64encode(b"old").decode()},
    )
    sec_create_bodies: list[k8s_client_models.V1Secret] = []
    core.read_namespaced_secret = AsyncMock(side_effect=[sec_existing, ApiException(status=404)])
    core.replace_namespaced_secret = AsyncMock(side_effect=ApiException(status=409))
    core.create_namespaced_secret = AsyncMock(
        side_effect=lambda namespace, body: sec_create_bodies.append(body) or body
    )

    await cp.upsert_secret_set("my-sec", {"NEW_KEY": "val"}, namespace="acme")
    assert len(sec_create_bodies) == 1
    assert sec_create_bodies[0].metadata.resource_version is None
    assert set(sec_create_bodies[0].data.keys()) == {"NEW_KEY"}

    # 3. Image pull secret: attempt 1 sets rv=77 -> 409; attempt 2 404 -> create has rv=None
    pull_existing = k8s_client_models.V1Secret(
        metadata=k8s_client_models.V1ObjectMeta(
            name="pull-sec",
            namespace="acme",
            resource_version="77",
            labels={LABEL_MANAGED_BY: MANAGED_BY_VALUE, LABEL_SECRET_TYPE: "image-pull-secret"},
        ),
        type="kubernetes.io/dockerconfigjson",
        data={".dockerconfigjson": "e30="},
    )
    pull_create_bodies: list[k8s_client_models.V1Secret] = []
    core.read_namespaced_secret = AsyncMock(side_effect=[pull_existing, ApiException(status=404)])
    core.create_namespaced_secret = AsyncMock(
        side_effect=lambda namespace, body: pull_create_bodies.append(body) or body
    )

    await cp.upsert_image_pull_secret(
        "pull-sec", server="ghcr.io", username="u", password="p", namespace="acme"
    )
    assert len(pull_create_bodies) == 1
    assert pull_create_bodies[0].metadata.resource_version is None


async def test_l3_scale_agent_invalidates_agent_cache() -> None:
    cp = K8sControlPlane(default_namespace="acme")
    cp.connected = True
    cp._core = SimpleNamespace()  # noqa: SLF001

    def _crd_obj(min_a: int, max_a: int) -> dict:
        return {
            "metadata": {"name": "bot", "namespace": "acme", "generation": 1},
            "spec": {
                "image": "repo/bot:v1",
                "scaling": {"minAgents": min_a, "maxAgents": max_a},
            },
            "status": {},
        }

    custom = SimpleNamespace(
        get_namespaced_custom_object=AsyncMock(side_effect=[_crd_obj(1, 5), _crd_obj(3, 10)]),
        patch_namespaced_custom_object=AsyncMock(return_value=_crd_obj(3, 10)),
    )
    cp._custom = custom  # noqa: SLF001

    first = await cp.get_agent_cached("bot", namespace="acme")
    assert first is not None and first.spec.scaling.minAgents == 1
    await cp.scale_agent("bot", min_agents=3, max_agents=10, namespace="acme")
    second = await cp.get_agent_cached("bot", namespace="acme")
    assert second is not None and second.spec.scaling.minAgents == 3
    assert custom.get_namespaced_custom_object.await_count == 2


# ---------- M-8 (route): create_project rejects duplicate name before creating K8s NS ----------


async def test_m8_create_project_checks_duplicate_name_and_cleans_up_on_integrity_error(
    gateway_app, asgi_client, login, k8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    from sqlalchemy.exc import IntegrityError

    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")
        ok = await client.post(
            "/v1/projects",
            json={"name": "acme-corp", "namespace": "acme-1"},
            headers=hdrs,
        )
        assert ok.status_code == 200, ok.text

        # Duplicate name with a NEW namespace must fail 409 WITHOUT creating the K8s namespace
        dup = await client.post(
            "/v1/projects",
            json={"name": "acme-corp", "namespace": "acme-leaked"},
            headers=hdrs,
        )
        assert dup.status_code == 409
        assert "acme-leaked" not in k8s.namespaces

        # Concurrent race: DB insert raises IntegrityError -> 409 AND newly created NS is deleted
        monkeypatch.setattr(
            app.state.ctx.sessions,
            "create_project",
            AsyncMock(side_effect=IntegrityError("stmt", {}, Exception("unique"))),
        )
        race = await client.post(
            "/v1/projects",
            json={"name": "race-org", "namespace": "race-ns"},
            headers=hdrs,
        )
        assert race.status_code == 409
        assert "race-ns" not in k8s.namespaces


# ---------- M-9: recording upload authenticates before acquiring upload semaphore ----------


async def test_m9_unauthenticated_recording_upload_does_not_acquire_semaphore(
    gateway_app, asgi_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import voiceplane_gateway.routes.internal as internal_mod

    # Replace semaphore with an already-exhausted 0-slot semaphore (any acquire would deadlock)
    exhausted = asyncio.Semaphore(0)
    monkeypatch.setattr(internal_mod, "_RECORDING_UPLOAD_SLOTS", exhausted)

    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        res = await asyncio.wait_for(
            client.post(
                "/internal/sessions/unknown-sess/recording",
                content=b"RIFF....WAVE",
                headers={
                    "Content-Type": "audio/wav",
                    "X-Voiceplane-Callback-Token": "forged-token",
                },
            ),
            timeout=1.5,
        )
        assert res.status_code == 401


# ---------- M-10: LiveKit SIP webhook sip.ruleID, room lock, maxDurationSeconds ----------


async def test_m10_livekit_sip_webhook_ignores_dialout_and_locked_room_and_records_max_dur(
    gateway_app, asgi_client, login, register_warm_pod, redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    lk_key = "lk-m10-key"
    lk_secret = "lk-m10-secret-32-chars-minimum-ok!"
    app = gateway_app(
        **_TEST_SETTINGS,
        livekit_enabled=True,
        livekit_api_key=lk_key,
        livekit_api_secret=lk_secret,
    )
    monkeypatch.setattr(
        "voiceplane_gateway.routes.public._activate_claimed_pod", AsyncMock(return_value=None)
    )

    def _signed(payload: dict) -> tuple[bytes, dict[str, str]]:
        raw = json.dumps(payload).encode("utf-8")
        sha = base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii")
        now = int(time.time())
        tok = jwt.encode(
            {"iss": lk_key, "nbf": now - 5, "exp": now + 60, "sha256": sha},
            lk_secret,
            algorithm="HS256",
        )
        return raw, {"Authorization": tok, "Content-Type": "application/json"}

    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")
        spec = VoiceAgentSpec(
            image="repo/bot:v1",
            session=SessionSpec(maxDurationSeconds=600),
        )
        dep = await client.post(
            "/v1/agents",
            json={"name": "sip-bot", "spec": spec.model_dump(mode="json")},
            headers=hdrs,
        )
        rev = dep.json()["revision"]
        await register_warm_pod("voiceplane-agents", "sip-bot", rev, "sip-pod-1", current=True)
        await register_warm_pod("voiceplane-agents", "sip-bot", rev, "sip-pod-2", current=True)

        app.state.ctx.livekit.list_sip_dispatch_rules = AsyncMock(
            return_value=[
                {
                    "sip_dispatch_rule_id": "SDR_inbound_1",
                    "rule": {"dispatch_rule_individual": {"room_prefix": "voiceplane-agents"}},
                    "metadata": json.dumps(
                        {"agentName": "sip-bot", "namespace": "voiceplane-agents"}
                    ),
                }
            ]
        )

        # 1. Dial-out / warm-transfer SIP participant without sip.ruleID is ignored (no RPC call!)
        raw1, h1 = _signed(
            {
                "event": "participant_joined",
                "room": {"name": "voiceplane-agents_dialout-1"},
                "participant": {
                    "identity": "pstn-1234",
                    "kind": "SIP",
                    "attributes": {"sip.callID": "call-dialout"},
                },
            }
        )
        r1 = await client.post("/internal/livekit/webhook", content=raw1, headers=h1)
        assert r1.status_code == 200
        assert r1.json()["dispatched"] is False
        app.state.ctx.livekit.list_sip_dispatch_rules.assert_not_awaited()

        # 2. Room holding livekit_room_lock_key is ignored even with sip.ruleID
        await redis.set(livekit_room_lock_key("voiceplane-agents_active-room"), "existing-sess")
        raw2, h2 = _signed(
            {
                "event": "participant_joined",
                "room": {"name": "voiceplane-agents_active-room"},
                "participant": {
                    "identity": "consult-1",
                    "kind": "SIP",
                    "attributes": {"sip.callID": "call-2", "sip.ruleID": "SDR_inbound_1"},
                },
            }
        )
        r2 = await client.post("/internal/livekit/webhook", content=raw2, headers=h2)
        assert r2.status_code == 200
        assert r2.json()["dispatched"] is False
        assert r2.json()["reason"] == "already_dispatched"

        # 3. Genuine inbound SIP with sip.ruleID dispatches AND saves maxDurationSeconds
        raw3, h3 = _signed(
            {
                "event": "participant_joined",
                "room": {"name": "sip-inbound-call-99"},
                "participant": {
                    "identity": "sip_+15551112222",
                    "kind": "SIP",
                    "attributes": {
                        "sip.callID": "call-3",
                        "sip.ruleID": "SDR_inbound_1",
                        "sip.phoneNumber": "+15551112222",
                    },
                },
            }
        )
        r3 = await client.post("/internal/livekit/webhook", content=raw3, headers=h3)
        assert r3.status_code == 200
        body3 = r3.json()
        assert body3["dispatched"] is True
        sess = await app.state.ctx.sessions.get_session(body3["sessionId"])
        assert sess is not None
        assert sess.metadata.get("maxDurationSeconds") == 600


# ---------- M-11 & L-2: /ws/session connect failure cleanup & ACTIVE_PROXIED_WEBSOCKETS ----------


async def test_m11_and_l2_ws_session_proxy_finishes_on_connect_error_and_counts_from_accept(
    redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from voiceplane_common.auth import mint_session_token

    secret = "ws-test-session-token-secret-32chars"
    sid = "ws-sess-1"
    tok = mint_session_token(
        secret=secret, session_id=sid, agent_name="bot", namespace="acme", ttl_seconds=60
    )
    active_sess = SessionRecordResponse(
        sessionId=sid,
        agentName="bot",
        namespace="acme",
        podName="bot-pod-1",
        revision="r1",
        transport="websocket",
        status="active",
        startedAt=datetime.now(UTC),
    )
    claimed = SimpleNamespace(
        pod_name="bot-pod-1",
        namespace="acme",
        agent_name="bot",
        revision="r1",
        ws_base_url="ws://10.0.0.5:8080",
    )
    finish_mock = AsyncMock(return_value=active_sess)
    monkeypatch.setattr("voiceplane_gateway.routes.public.finish_session", finish_mock)

    observed_during_connect: list[int] = []

    async def _failing_connect(*_args, **_kwargs):
        observed_during_connect.append(ws_transport.ACTIVE_PROXIED_WEBSOCKETS)
        raise OSError("connection refused")

    monkeypatch.setattr(
        "voiceplane_gateway.transports.websocket._proxy_websocket_to_pod", _failing_connect
    )

    ctx = SimpleNamespace(
        settings=SimpleNamespace(session_token_secret=secret),
        redis=redis,
        pool=SimpleNamespace(get_session_pod=AsyncMock(return_value=claimed)),
        sessions=SimpleNamespace(get_session=AsyncMock(return_value=active_sess)),
    )
    fake_ws = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)),
        accept=AsyncMock(),
        close=AsyncMock(),
    )

    assert ws_transport.ACTIVE_PROXIED_WEBSOCKETS == 0
    await websocket_session_proxy(fake_ws, sid, token=tok)  # type: ignore[arg-type]
    # L-2: counted exactly once (not 0 and not 2!) during pod connect, then back to 0
    assert observed_during_connect == [1]
    assert ws_transport.ACTIVE_PROXIED_WEBSOCKETS == 0
    # M-11: finish_session called on pod connect failure
    finish_mock.assert_awaited_once()
    assert finish_mock.await_args.kwargs["status"] == "error"
    assert finish_mock.await_args.kwargs["stop_runner"] is True


async def test_l2_telephony_ws_counts_active_during_handshake_before_pod_connect(
    redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed_during_handshake: list[int] = []

    async def _handshake(*_args, **_kwargs):
        observed_during_handshake.append(ws_transport.ACTIVE_PROXIED_WEBSOCKETS)
        raise TimeoutError("no start event")

    monkeypatch.setattr("voiceplane_gateway.routes.public.read_telephony_handshake", _handshake)
    monkeypatch.setattr(
        "voiceplane_gateway.routes.public._authenticate_telephony_ws",
        AsyncMock(return_value=SimpleNamespace(ok=True, token_deferred=False)),
    )
    monkeypatch.setattr(
        "voiceplane_gateway.routes.public.enforce_rate_limit", AsyncMock(return_value=None)
    )
    ctx = SimpleNamespace(
        settings=SimpleNamespace(rate_limit_start_rpm=100),
        redis=redis,
    )
    fake_ws = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)),
        scope={},
        headers={},
        client=SimpleNamespace(host="127.0.0.1"),
        accept=AsyncMock(),
        close=AsyncMock(),
    )

    assert ws_transport.ACTIVE_PROXIED_WEBSOCKETS == 0
    await websocket_telephony_proxy(fake_ws, "twilio")  # type: ignore[arg-type]
    assert observed_during_handshake == [1]
    assert ws_transport.ACTIVE_PROXIED_WEBSOCKETS == 0


# ---------- M-12 (gateway side): _select_release_track & get_agent_canary metrics ----------


async def test_m12_canary_select_and_metrics_track_effective_revision_after_secret_rotation(
    gateway_app, asgi_client, login, k8s
) -> None:
    base_spec = VoiceAgentSpec(
        image="repo/bot:v1",
        secretRefs=["api-keys"],
        secretDigests={"api-keys": "digest-v1"},
    )
    canary_rev_orig = "canrev0001"
    spec_before = base_spec.model_copy(
        update={
            "canary": CanarySpec(
                revision=canary_rev_orig,
                weight=50,
                image="repo/bot:v2",
                secretRefs=["api-keys"],
            )
        }
    )
    spec_after = spec_before.model_copy(update={"secretDigests": {"api-keys": "digest-v2"}})

    eff_before = compute_canary_revision(spec_before)
    eff_after = compute_canary_revision(spec_after)
    assert eff_before is not None and eff_after is not None
    assert eff_after != eff_before
    assert eff_after != canary_rev_orig

    # _select_release_track must return compute_canary_revision(spec), NOT raw canary.revision
    rev, track = _select_release_track(spec_after, canary_header="canary")
    assert track == "canary"
    assert rev == eff_after

    # GET /v1/agents/{name}/canary aggregates metrics across BOTH declared and effective revisions
    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")
        await k8s.upsert_agent("m12-bot", spec_after, namespace="voiceplane-agents")
        store = app.state.ctx.sessions

        # 1 session on original canary.revision, 2 sessions on rotated effective canary revision
        await store.create_session(
            session_id="s-old-can",
            agent_name="m12-bot",
            namespace="voiceplane-agents",
            pod_name="p1",
            revision=canary_rev_orig,
            transport="websocket",
        )
        await store.complete_session("s-old-can", status="completed")

        for sid in ("s-new-can-1", "s-new-can-2"):
            await store.create_session(
                session_id=sid,
                agent_name="m12-bot",
                namespace="voiceplane-agents",
                pod_name="p2",
                revision=eff_after,
                transport="websocket",
            )
            await store.complete_session(sid, status="completed")

        # 1 session on stable revision
        await store.create_session(
            session_id="s-stable",
            agent_name="m12-bot",
            namespace="voiceplane-agents",
            pod_name="p3",
            revision=compute_revision(spec_after),
            transport="websocket",
        )
        await store.complete_session("s-stable", status="completed")

        res = await client.get("/v1/agents/m12-bot/canary", headers=hdrs)
        assert res.status_code == 200
        body = res.json()
        assert body["active"] is True
        assert body["canaryRevision"] == canary_rev_orig
        assert body["stableMetrics"]["totalSessions"] == 1
        assert body["canaryMetrics"]["totalSessions"] == 3
        assert body["canaryMetrics"]["completedSessions"] == 3


# ---------- M-28 & L-4: /v1/sessions cursor + X-Next-Cursor + hardened before= ----------


async def test_m28_and_l4_list_sessions_cursor_pagination_and_before_hardening(
    gateway_app, asgi_client, login
) -> None:
    # L-4: Unicode digits & overflow timestamps must raise HTTP 400 (never 500)
    for bad in ("²:sess1", "9999999999999999999999999:sess1", "abc:sess1", "12345:", ":s1"):
        with pytest.raises(HTTPException) as exc:
            _parse_session_cursor(bad)
        assert exc.value.status_code == 400

    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        hdrs = await login(client, "sysadmin@voiceplane.local", "StrongAdminPassword123!")
        store = app.state.ctx.sessions
        for i in range(4):
            await store.create_session(
                session_id=f"sess-page-{i}",
                agent_name="bot",
                namespace="voiceplane-agents",
                pod_name=f"pod-{i}",
                revision="r1",
                transport="websocket",
            )

        # Page 1 (limit=2 of 4): returns 2 rows AND emits X-Next-Cursor
        p1 = await client.get("/v1/sessions?limit=2", headers=hdrs)
        assert p1.status_code == 200
        rows1 = p1.json()
        assert len(rows1) == 2
        next_cursor = p1.headers.get("X-Next-Cursor")
        assert next_cursor

        # Page 2 (exact boundary: remaining 2 rows with limit=2): NO X-Next-Cursor!
        p2 = await client.get(f"/v1/sessions?limit=2&cursor={next_cursor}", headers=hdrs)
        assert p2.status_code == 200
        rows2 = p2.json()
        assert len(rows2) == 2
        assert "X-Next-Cursor" not in p2.headers

        # Zero overlap across pages and all 4 sessions returned
        ids1 = [r["sessionId"] for r in rows1]
        ids2 = [r["sessionId"] for r in rows2]
        assert set(ids1).isdisjoint(set(ids2))
        assert set(ids1) | set(ids2) == {f"sess-page-{i}" for i in range(4)}

        # Malformed cursor returns HTTP 400
        bad_cur = await client.get("/v1/sessions?cursor=not-valid-base64!!!", headers=hdrs)
        assert bad_cur.status_code == 400


# ---------- L-1 (webhooks.py): delivery attempt honors remaining lease budget ----------


async def test_l1_execute_claimed_delivery_skips_expired_lease_and_caps_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from voiceplane_gateway.webhooks import _execute_claimed_delivery

    post_mock = AsyncMock(return_value=(True, 200, None, False))
    monkeypatch.setattr("voiceplane_gateway.webhooks.attempt_webhook_post", post_mock)
    finish_mock = AsyncMock(return_value=True)
    ctx = SimpleNamespace(
        settings=SimpleNamespace(webhook_lease_seconds=60),
        sessions=SimpleNamespace(finish_webhook_delivery=finish_mock),
    )
    hook = SimpleNamespace(id="h1", url="https://hooks.example.com/e", secret="s", is_active=True)

    # Lease already expired -> must NOT fire HTTP POST (prevents duplicate send)
    expired = SimpleNamespace(
        id="d1",
        attempts=1,
        lease_token="tok-1",
        status_code=None,
        error=None,
        event_type="session.completed",
        payload_json="{}",
        next_retry_at=datetime.now(UTC) - timedelta(seconds=2),
    )
    await _execute_claimed_delivery(ctx, expired, hook, max_attempts=3, lease_seconds=60)  # type: ignore[arg-type]
    post_mock.assert_not_awaited()
    finish_mock.assert_awaited_once()
    assert finish_mock.await_args.kwargs["success"] is False


# ---------- L-5: resolve_agent_daily_provisioner uses get_agent_cached and raises 503 ----------


async def test_l5_resolve_agent_daily_provisioner_uses_cache_and_raises_503_on_k8s_error() -> None:
    platform_daily = DailyProvisioner(api_key="platform-key")
    k8s_ok = SimpleNamespace(
        connected=True,
        get_agent_cached=AsyncMock(return_value=None),
        get_agent=AsyncMock(side_effect=AssertionError("must use get_agent_cached")),
    )
    ctx_ok = SimpleNamespace(k8s=k8s_ok, daily=platform_daily)
    assert await resolve_agent_daily_provisioner(ctx_ok, "bot", "acme") is platform_daily  # type: ignore[arg-type]
    k8s_ok.get_agent_cached.assert_awaited_once_with("bot", namespace="acme")

    k8s_err = SimpleNamespace(
        connected=True,
        get_agent_cached=AsyncMock(side_effect=RuntimeError("apiserver down")),
    )
    ctx_err = SimpleNamespace(k8s=k8s_err, daily=platform_daily)
    with pytest.raises(HTTPException) as exc:
        await resolve_agent_daily_provisioner(ctx_err, "bot", "acme")  # type: ignore[arg-type]
    assert exc.value.status_code == 503


# ---------- L-6: wildcard SCIM token excludes system_admin from list responses ----------


async def test_l6_wildcard_scim_token_excludes_system_admin_from_user_list(
    gateway_app, asgi_client
) -> None:
    app = gateway_app(**_TEST_SETTINGS)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        store = app.state.ctx.sessions
        await store.create_scim_user(
            email="sys-idp@example.com",
            name="IdP SysAdmin",
            role="system_admin",
            allowed_namespaces=["*"],
        )
        normal = await store.create_scim_user(
            email="user-idp@example.com",
            name="IdP User",
            role="operator",
            allowed_namespaces=["voiceplane-agents"],
        )
        wild_tok = await store.create_scim_token(name="okta-wild", allowed_namespaces=["*"])

        res = await client.get(
            "/scim/v2/Users",
            headers={"Authorization": f"Bearer {wild_tok.token}"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["totalResults"] == 1
        assert [u["id"] for u in body["Resources"]] == [normal.id]
