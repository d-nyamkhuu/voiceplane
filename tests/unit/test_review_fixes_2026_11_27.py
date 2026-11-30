"""Regression tests for the fixes in docs/review-findings-2026-11-27.md."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError
from voiceplane_common.models import SipDispatchRuleCreateRequest
from voiceplane_gateway.routes.public import _match_sip_dispatch_rule


def _rule(rule_id: str, prefix: str, agent: str | None, ns: str | None) -> dict:
    meta = {k: v for k, v in {"agentName": agent, "namespace": ns}.items() if v}
    return {
        "sip_dispatch_rule_id": rule_id,
        "rule": {"dispatch_rule_individual": {"room_prefix": prefix}},
        "metadata": json.dumps(meta),
    }


# ---------- SEC-1: SIP dispatch-rule matching ----------


def test_sec1_rule_id_match_wins_over_earlier_prefix_match() -> None:
    rules = [_rule("SDR_b", "sip-", "bot-b", "tenant-b"), _rule("SDR_a", "sip-", "bot-a", "acme")]
    assert _match_sip_dispatch_rule(rules, room_name="sip-_+1555_x", rule_id="SDR_a") == (
        "bot-a",
        "acme",
    )


def test_sec1_rule_id_without_match_does_not_fall_back_to_prefix() -> None:
    rules = [_rule("SDR_b", "sip-", "bot-b", "tenant-b")]
    assert _match_sip_dispatch_rule(rules, room_name="sip-_+1555_x", rule_id="SDR_zz") is None


def test_sec1_prefix_cannot_target_another_tenants_gateway_rooms() -> None:
    rules = [_rule("SDR_b", "acme", "bot-b", "tenant-b")]
    assert _match_sip_dispatch_rule(rules, room_name="acme_support", rule_id="") is None


def test_sec1_prefix_without_rule_id_is_rejected() -> None:
    # M-10: dial-out and warm-transfer SIP participants lack sip.ruleID and join same-tenant
    # rooms, so even same-namespace prefix fallback without sip.ruleID is refused.
    rules = [_rule("SDR_a", "acme", "bot-a", "acme")]
    assert _match_sip_dispatch_rule(rules, room_name="acme_+1555_x", rule_id="") is None


def test_sec1_ambiguous_prefix_across_tenants_is_refused() -> None:
    rules = [_rule("SDR_a", "sip-", "bot-a", "acme"), _rule("SDR_b", "sip-", "bot-b", "tenant-b")]
    assert _match_sip_dispatch_rule(rules, room_name="sip-_+1555_x", rule_id="") is None


def test_sec1_rule_without_namespace_is_ignored() -> None:
    rules = [_rule("SDR_a", "sip-", "bot-a", None)]
    assert _match_sip_dispatch_rule(rules, room_name="sip-_+1555_x", rule_id="SDR_a") is None


def test_sec1_room_prefix_rejects_namespace_separator() -> None:
    assert SipDispatchRuleCreateRequest(name="r").roomPrefix == "sip-"
    with pytest.raises(ValidationError):
        SipDispatchRuleCreateRequest(name="r", roomPrefix="acme_")


# ---------- POD-1: claim never succeeds on an unpatched or vanished pod ----------
# (Now: the claim is one conditional patch on the pod; see docs/design/pool-state-in-kubernetes.md.)


async def test_pod1_claim_skips_a_vanished_warm_pod_and_takes_next(k8s, make_pool) -> None:
    from voiceplane_common.crd import VoiceAgentSpec, compute_revision

    spec = VoiceAgentSpec(image="img:1")
    rev = compute_revision(spec)
    ns, agent = "voiceplane-agents", "bot"
    k8s.add_pod(ns, "bot-ghost", agent=agent, revision=rev)
    k8s.add_pod(ns, "bot-live", agent=agent, revision=rev)
    pool = await make_pool()
    k8s.gone_pods.add("bot-ghost")  # deleted behind the cache's back: the patch gets a 404
    claimed = await pool.claim_pod(ns, agent, spec, "sess-1")
    assert claimed.pod_name == "bot-live"
    assert k8s.pod_labels(ns, "bot-live")["voiceplane.io/session-id"] == "sess-1"


async def test_pod1_claim_with_unknown_outcome_is_decided_by_reading_the_pod(
    k8s, make_pool
) -> None:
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


async def test_pod1_json_patch_pod_maps_api_errors() -> None:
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


# ---------- SEC-2: CSRF cookie detection uses the auth parser ----------


def test_sec2_malformed_cookie_does_not_hide_session_cookie() -> None:
    from starlette.datastructures import Headers
    from voiceplane_gateway.csrf import CookieOriginCheckMiddleware

    mw = CookieOriginCheckMiddleware(
        None, cookie_names=("__Host-voiceplane_session",), trusted_origins=[]
    )
    raw = 'x=a"b; __Host-voiceplane_session=tok'
    assert mw._carries_session_cookie(Headers({"cookie": raw})) is True
    assert mw._carries_session_cookie(Headers({"cookie": "other=1"})) is False


# ---------- SPEC-1: field-scoped and generation-checked agent writes ----------


class _FakeCustomApi:
    def __init__(self, obj: dict) -> None:
        self.obj = obj
        self.replaced: list[dict] = []

    async def get_namespaced_custom_object(self, **_kw: object) -> dict:
        import copy

        return copy.deepcopy(self.obj)

    async def replace_namespaced_custom_object(self, **kw: object) -> dict:
        body = kw["body"]
        assert isinstance(body, dict)
        self.replaced.append(body)
        self.obj = {**body, "metadata": {**body["metadata"], "generation": 8}}
        return self.obj


def _control_plane(obj: dict):
    from unittest.mock import MagicMock

    from voiceplane_gateway.k8s_client import K8sControlPlane

    cp = K8sControlPlane(default_namespace="ns")
    cp.connected = True
    cp._core = MagicMock()
    cp._custom = _FakeCustomApi(obj)  # type: ignore[assignment]
    return cp


def _stored_agent(**spec_overrides: object) -> dict:
    from voiceplane_common.crd import VoiceAgentSpec

    spec = VoiceAgentSpec(image="img:1").model_dump(mode="json", exclude_none=True)
    spec.update(spec_overrides)
    return {
        "metadata": {
            "name": "bot",
            "namespace": "ns",
            "resourceVersion": "41",
            "generation": 7,
            "finalizers": ["kopf.zalando.org/KopfFinalizerMarker"],
            "annotations": {"kopf.zalando.org/last-handled-configuration": "{}"},
        },
        "spec": spec,
    }


async def test_spec1_mutator_applies_to_latest_spec_and_keeps_metadata() -> None:
    stored = _stored_agent()
    stored["spec"]["scaling"]["maxAgents"] = 9  # a concurrent scale the caller never saw
    cp = _control_plane(stored)
    res = await cp.upsert_agent(
        "bot", namespace="ns", mutate=lambda s: s.model_copy(update={"rolloutNonce": "abcd"})
    )
    assert res.spec.scaling.maxAgents == 9
    assert res.spec.rolloutNonce == "abcd"
    body = cp._custom.replaced[-1]  # type: ignore[union-attr]
    assert body["metadata"]["finalizers"] == ["kopf.zalando.org/KopfFinalizerMarker"]
    assert "kopf.zalando.org/last-handled-configuration" in body["metadata"]["annotations"]
    assert body["metadata"]["resourceVersion"] == "41"


async def test_spec1_stale_generation_is_a_conflict() -> None:
    from voiceplane_common.crd import VoiceAgentSpec
    from voiceplane_gateway.k8s_client import AgentSpecConflictError

    cp = _control_plane(_stored_agent())
    with pytest.raises(AgentSpecConflictError):
        await cp.upsert_agent(
            "bot", VoiceAgentSpec(image="img:2"), namespace="ns", expected_generation=6
        )
    res = await cp.upsert_agent(
        "bot", VoiceAgentSpec(image="img:2"), namespace="ns", expected_generation=7
    )
    assert res.spec.image == "img:2"
    assert res.generation == 8


# ---------- SPEC-4: atomic org concurrent-session reservation ----------


async def test_spec4_concurrent_reservations_never_exceed_limit(redis) -> None:
    import asyncio

    from voiceplane_gateway.org_quota import (
        ensure_seeded,
        release_org_session,
        reserve_org_session,
    )

    # Four calls already running before the reservation set existed.
    await ensure_seeded(redis, "acme", ["r1", "r2", "r3", "r4"], ttl_seconds=600)

    async def attempt(i: int) -> bool:
        granted, _ = await reserve_org_session(
            redis, "acme", f"s{i}", limit=5, db_active=4, ttl_seconds=600
        )
        return granted

    results = await asyncio.gather(*(attempt(i) for i in range(10)))
    assert sum(results) == 1
    winner = f"s{results.index(True)}"
    await release_org_session(redis, "acme", winner)
    granted, _ = await reserve_org_session(
        redis, "acme", "late", limit=5, db_active=4, ttl_seconds=600
    )
    assert granted


# ---------- RES-2 / OPS-1: readiness is local, draining fails it ----------


async def test_res2_readyz_draining_and_dependency_outage(
    tmp_path, gateway_app, asgi_client, monkeypatch
) -> None:
    from unittest.mock import AsyncMock

    import voiceplane_gateway.drain as drain

    monkeypatch.setattr(drain, "DRAIN_FILE", tmp_path / "draining")
    app = gateway_app(auth_mode="optional", dashboard_dist_dir=str(tmp_path / "no-dist"))
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        app.state.ctx.sessions.ping = AsyncMock(side_effect=ConnectionError("db down"))
        res = await client.get("/readyz")
        assert res.status_code == 200 and res.json()["status"] == "degraded"
        drain.mark_draining()
        res = await client.get("/readyz")
        assert res.status_code == 503
        assert res.json()["status"] == "draining"
        assert res.json()["activeWebsockets"] == 0


def test_ops1_drain_returns_once_no_websockets_remain(tmp_path, monkeypatch) -> None:
    import voiceplane_gateway.drain as drain

    monkeypatch.setattr(drain, "DRAIN_FILE", tmp_path / "draining")
    monkeypatch.setattr(drain, "_ENDPOINT_PROPAGATION_SECONDS", 0.0)
    counts = iter([2, 1, 0])
    monkeypatch.setattr(drain, "_active_websockets", lambda _url: next(counts))
    assert drain.drain(budget_seconds=5, url="http://x/readyz", poll_seconds=0.0) == 0
    assert drain.is_draining()


# ---------- POD-5: finish_session isolates steps; the reaper retries a failed release ----------


async def test_pod5_failed_release_does_not_stop_the_other_steps(redis) -> None:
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


# ---------- ERR-3: one failing agent doesn't stop the secret roll ----------


async def test_err3_secret_roll_continues_past_a_failing_agent() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from voiceplane_common.crd import VoiceAgentSpec
    from voiceplane_gateway.k8s_client import SecretRollError, roll_agents_using_secret

    def agent(name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name, spec=VoiceAgentSpec(image="i:1", secretRefs=["keys"]))

    async def upsert(name: str, namespace: str, mutate):  # noqa: ANN001
        if name == "a":
            raise RuntimeError("422 from CEL")
        return SimpleNamespace(spec=mutate(agent(name).spec))

    k8s = SimpleNamespace(
        connected=True,
        get_secret_data=AsyncMock(return_value={"K": "v"}),
        list_agents=AsyncMock(return_value=[agent("a"), agent("b")]),
        upsert_agent=upsert,
        get_agent_code=AsyncMock(return_value=None),
    )
    sessions = SimpleNamespace(record_agent_revision=AsyncMock())
    ctx = SimpleNamespace(k8s=k8s, sessions=sessions)
    with pytest.raises(SecretRollError) as err:
        await roll_agents_using_secret(ctx, "ns", "keys")  # type: ignore[arg-type]
    assert err.value.rolled == ["b"]
    assert set(err.value.failed) == {"a"}
