"""Kubernetes-native warm pool: watches, stale pods, canary waiters and claims
(docs/design/pool-state-in-kubernetes.md).

- The Gateway never reads pods cluster-wide: one list+watch per served namespace, following
  the tenant namespaces as organizations come and go (the chart test is in
  test_chart_security.py).
- The reaper releases the stale pod it found, not the pod the session record names.
- The session index does not flip to a second pod labelled with the same session.
- A canary-track cold-start waiter follows the spec when the canary changes or goes away.
- The operator's maxDuration watchdog leaves the Runner's own timeout room to fire first.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_common.constants import (
    LABEL_AGENT,
    LABEL_MANAGED_BY,
    LABEL_REVISION,
    LABEL_SESSION_ID,
    LABEL_STATE,
    MANAGED_BY_VALUE,
    PodState,
)
from voiceplane_common.crd import (
    CanarySpec,
    ScalingSpec,
    SessionSpec,
    VoiceAgentSpec,
    compute_canary_revision,
    compute_revision,
)
from voiceplane_gateway.k8s_client import K8sControlPlane
from voiceplane_gateway.pod_cache import PodCache
from voiceplane_gateway.session_lifecycle import release_stale_session_pods
from voiceplane_operator.reconciler import (
    MAX_DURATION_WATCHDOG_GRACE_SECONDS,
    PodSnapshot,
    plan_reconciliation,
)

AGENTS_NS, TENANT_NS, AGENT = "voiceplane-agents", "org-acme", "bot"


async def _until(cond: Callable[[], bool], timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not cond():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.01)


@contextlib.asynccontextmanager
async def _running(cache: PodCache) -> AsyncIterator[asyncio.Task[None]]:
    task = asyncio.create_task(cache.run())
    try:
        yield task
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# ---------------------------------------------------- per-namespace pod watches


def _raw_pod(namespace: str, name: str, rv: int, **labels: str) -> dict[str, Any]:
    return {
        "metadata": {
            "name": name,
            "namespace": namespace,
            "uid": f"uid-{name}",
            "resourceVersion": str(rv),
            "labels": {
                LABEL_MANAGED_BY: MANAGED_BY_VALUE,
                LABEL_AGENT: AGENT,
                LABEL_REVISION: "r1",
                LABEL_STATE: PodState.WARM.value,
                **labels,
            },
            "annotations": {},
        },
        "status": {
            "phase": "Running",
            "podIP": "10.0.0.9",
            "conditions": [{"type": "Ready", "status": "True"}],
        },
    }


class NamespacedApi:
    """API-server-like pod source with no cluster-wide view: pods are listed and watched one
    namespace at a time, tenant namespaces through a namespace watch (DELETED = gone or no
    longer a tenant)."""

    def __init__(self, *namespaces: str) -> None:
        self.rv = 100
        self.namespaces = set(namespaces)
        self.pods: dict[str, dict[str, dict[str, Any]]] = {ns: {} for ns in namespaces}
        self.pod_events: list[tuple[int, str, dict[str, Any]]] = []
        self.ns_events: list[tuple[int, dict[str, Any]]] = []
        self.signal = asyncio.Event()
        self.pod_lists: Counter[str] = Counter()
        self.watch_rvs: list[tuple[str, str]] = []
        self.forbidden: set[str] = set()
        self.expire_next_watch: set[str] = set()

    def _wake(self) -> None:
        signal, self.signal = self.signal, asyncio.Event()
        signal.set()

    def add_namespace(self, ns: str) -> None:
        self.rv += 1
        self.namespaces.add(ns)
        self.pods.setdefault(ns, {})
        obj = {"metadata": {"name": ns, "resourceVersion": str(self.rv)}}
        self.ns_events.append((self.rv, {"type": "ADDED", "object": obj}))
        self._wake()

    def remove_namespace(self, ns: str) -> None:
        self.rv += 1
        self.namespaces.discard(ns)
        obj = {"metadata": {"name": ns, "resourceVersion": str(self.rv)}}
        self.ns_events.append((self.rv, {"type": "DELETED", "object": obj}))
        self._wake()

    def put_pod(self, ns: str, name: str, **labels: str) -> None:
        self.rv += 1
        etype = "MODIFIED" if name in self.pods[ns] else "ADDED"
        raw = _raw_pod(ns, name, self.rv, **labels)
        self.pods[ns][name] = raw
        self.pod_events.append((self.rv, ns, {"type": etype, "object": copy.deepcopy(raw)}))
        self._wake()

    async def list_pod_namespaces(self) -> tuple[list[str], str]:
        return sorted(self.namespaces), str(self.rv)

    async def watch_pod_namespaces(self, resource_version: str) -> AsyncIterator[dict[str, Any]]:
        since = int(resource_version)
        while True:
            signal = self.signal
            pending = [(rv, e) for rv, e in self.ns_events if rv > since]
            for rv, event in pending:
                since = rv
                yield copy.deepcopy(event)
            if not pending:
                await signal.wait()

    async def list_namespace_pods(self, namespace: str) -> tuple[list[dict[str, Any]], str]:
        if namespace in self.forbidden:
            raise ApiException(status=403, reason="Forbidden")
        self.pod_lists[namespace] += 1
        return [copy.deepcopy(p) for p in self.pods[namespace].values()], str(self.rv)

    async def watch_namespace_pods(
        self, namespace: str, resource_version: str
    ) -> AsyncIterator[dict[str, Any]]:
        self.watch_rvs.append((namespace, resource_version))
        if namespace in self.expire_next_watch:
            self.expire_next_watch.discard(namespace)
            raise ApiException(status=410, reason="Gone")
        since = int(resource_version)
        while True:
            signal = self.signal
            pending = [(rv, e) for rv, ns, e in self.pod_events if ns == namespace and rv > since]
            for rv, event in pending:
                since = rv
                yield copy.deepcopy(event)
            if not pending:
                await signal.wait()


async def test_cache_watches_each_served_namespace_and_follows_tenant_namespaces() -> None:
    api = NamespacedApi(AGENTS_NS, TENANT_NS)
    api.put_pod(AGENTS_NS, "a1")
    api.put_pod(TENANT_NS, "t1", **{LABEL_STATE: "active", LABEL_SESSION_ID: "s1"})
    cache = PodCache(api, relist_backoff_seconds=0.01)
    lost: list[str] = []
    cache.on_call_pod_lost = lambda pod, reason: lost.append(pod.name)
    async with _running(cache):
        assert await cache.wait_synced(2.0)
        assert cache.namespaces == {AGENTS_NS, TENANT_NS}
        assert cache.get(AGENTS_NS, "a1") and cache.get(TENANT_NS, "t1")

        # A new organization's namespace: its pods are watched from then on.
        api.add_namespace("org-new")
        api.put_pod("org-new", "n1")
        await _until(lambda: cache.get("org-new", "n1") is not None)
        # Events keep flowing in every namespace.
        api.put_pod(TENANT_NS, "t2")
        await _until(lambda: cache.get(TENANT_NS, "t2") is not None)

        # The namespace stops being a tenant: its watch stops and its pods leave the cache,
        # without ending their calls (a deleted namespace's pods report themselves).
        api.remove_namespace(TENANT_NS)
        await _until(lambda: TENANT_NS not in cache.namespaces)
        assert cache.get(TENANT_NS, "t1") is None and cache.get(TENANT_NS, "t2") is None
        assert cache.by_session("s1") is None
        assert lost == []
        assert cache.get(AGENTS_NS, "a1") is not None


async def test_a_410_in_one_namespace_relists_only_that_namespace() -> None:
    api = NamespacedApi(AGENTS_NS, TENANT_NS)
    api.put_pod(AGENTS_NS, "a1")
    api.put_pod(TENANT_NS, "t1")
    api.expire_next_watch.add(TENANT_NS)
    cache = PodCache(api, relist_backoff_seconds=0.01)
    async with _running(cache):
        assert await cache.wait_synced(2.0)
        await _until(lambda: api.pod_lists[TENANT_NS] >= 2)
        await asyncio.sleep(0.05)
        assert api.pod_lists[AGENTS_NS] == 1, "the other namespace keeps its watch"
        # Each namespace resumes from its own list's resourceVersion.
        assert all(rv.isdigit() for _, rv in api.watch_rvs)
        api.put_pod(TENANT_NS, "t2")
        await _until(lambda: cache.get(TENANT_NS, "t2") is not None)


async def test_a_namespace_the_gateway_cannot_read_yet_does_not_block_the_first_sync() -> None:
    api = NamespacedApi(AGENTS_NS, "org-no-rolebinding-yet")
    api.forbidden.add("org-no-rolebinding-yet")
    api.put_pod(AGENTS_NS, "a1")
    cache = PodCache(api, relist_backoff_seconds=0.01)
    async with _running(cache):
        assert await cache.wait_synced(2.0)
        assert cache.get(AGENTS_NS, "a1") is not None
        # Once the RoleBinding exists, the retry picks its pods up.
        api.put_pod("org-no-rolebinding-yet", "late")
        api.forbidden.clear()
        await _until(lambda: cache.get("org-no-rolebinding-yet", "late") is not None, 3.0)


class _RawResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status, self._body, self.reason = status, body, ""

    async def read(self) -> bytes:
        return self._body

    def release(self) -> None:
        return None


def _control_plane(core: Any) -> K8sControlPlane:
    cp = K8sControlPlane.__new__(K8sControlPlane)
    cp.default_namespace = AGENTS_NS
    cp._core, cp._custom, cp.connected = core, SimpleNamespace(), True
    cp._watch_core = core
    return cp


async def test_the_gateway_client_lists_pods_per_namespace_never_cluster_wide() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def list_namespace(**kw: Any) -> _RawResponse:
        calls.append(("namespaces", kw))
        page = {
            "metadata": {"resourceVersion": "7"},
            "items": [{"metadata": {"name": TENANT_NS}}],
        }
        return _RawResponse(200, json.dumps(page).encode())

    async def list_namespaced_pod(**kw: Any) -> _RawResponse:
        calls.append(("pods", kw))
        page = {"metadata": {"resourceVersion": "9"}, "items": []}
        return _RawResponse(200, json.dumps(page).encode())

    async def cluster_wide(**_kw: Any) -> Any:
        raise AssertionError("the Gateway may not list pods cluster-wide")

    core = SimpleNamespace(
        list_namespace=list_namespace,
        list_namespaced_pod=list_namespaced_pod,
        list_pod_for_all_namespaces=cluster_wide,
    )
    cp = _control_plane(core)
    assert not hasattr(cp, "list_managed_pods"), "no cluster-wide pod listing is left"
    # The agents namespace is always served, labelled as a tenant or not.
    assert await cp.list_pod_namespaces() == (sorted([AGENTS_NS, TENANT_NS]), "7")
    assert calls[0][1]["label_selector"] == "voiceplane.io/tenant=true"
    assert await cp.list_namespace_pods(TENANT_NS) == ([], "9")
    assert calls[1][1]["namespace"] == TENANT_NS
    assert calls[1][1]["label_selector"] == f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE}"


async def test_the_namespace_watch_never_drops_the_agents_namespace(monkeypatch) -> None:
    from voiceplane_gateway import k8s_client

    events = [
        {"type": "DELETED", "raw_object": {"metadata": {"name": AGENTS_NS}}},
        {"type": "DELETED", "raw_object": {"metadata": {"name": TENANT_NS}}},
    ]
    seen_kwargs: dict[str, Any] = {}

    class FakeWatch:
        async def _gen(self) -> AsyncIterator[dict[str, Any]]:
            for event in events:
                yield event

        def stream(self, func: Any, **kwargs: Any) -> AsyncIterator[dict[str, Any]]:
            seen_kwargs.update(kwargs, func=func)
            return self._gen()

        async def close(self) -> None:
            return None

    monkeypatch.setattr(k8s_client.watch, "Watch", FakeWatch)
    core = SimpleNamespace(list_namespace=object())
    cp = _control_plane(core)
    got = [e async for e in cp.watch_pod_namespaces("5")]
    assert [e["object"]["metadata"]["name"] for e in got] == [TENANT_NS]
    assert seen_kwargs["func"] is core.list_namespace
    assert seen_kwargs["resource_version"] == "5"
    assert seen_kwargs["allow_watch_bookmarks"] is True


# ---------------------------------------------- two pods labelled for one session


def _make_active(k8s: Any, name: str, session_id: str, *, age: float = 600) -> None:
    k8s.add_pod(
        AGENTS_NS, name, agent=AGENT, revision="r1", state=PodState.ACTIVE, session_id=session_id
    )
    k8s.update_pod(
        AGENTS_NS,
        name,
        lambda raw: raw["metadata"]["annotations"].update(
            {"voiceplane.io/session-started-at": str(time.time() - age)}
        ),
    )


async def _store(tmp_path: Path, *sessions: tuple[str, str]) -> Any:
    from voiceplane_gateway.db import SessionStore

    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'sessions.db'}")
    await store.init_db()
    for sid, pod in sessions:
        await store.create_session(
            session_id=sid,
            agent_name=AGENT,
            namespace=AGENTS_NS,
            pod_name=pod,
            revision="r1",
            transport="websocket",
        )
    return store


async def test_the_reaper_releases_the_stale_pod_it_found_not_the_recorded_one(
    redis, k8s, make_pool, tmp_path: Path
) -> None:
    store = await _store(tmp_path, ("s1", "pod-live"))
    try:
        # The call ran on pod-live and was released normally; pod-stale still carries s1
        # (its claim rollback failed silently).
        k8s.add_pod(AGENTS_NS, "pod-live", agent=AGENT, revision="r1", state=PodState.TERMINATED)
        _make_active(k8s, "pod-stale", "s1")
        await store.complete_session("s1", status="completed", exit_reason=None)
        pool = await make_pool()
        ctx = SimpleNamespace(redis=redis, k8s=k8s, pool=pool, sessions=store)
        assert await release_stale_session_pods(ctx, grace_seconds=90) == 1  # type: ignore[arg-type]
        labels = k8s.pod_labels(AGENTS_NS, "pod-stale")
        assert labels[LABEL_STATE] == "terminated" and LABEL_SESSION_ID not in labels
        await k8s.settle()
        assert await release_stale_session_pods(ctx, grace_seconds=90) == 0  # type: ignore[arg-type]
    finally:
        await store.close()


async def test_the_reaper_frees_a_second_pod_of_a_call_that_is_still_running(
    redis, k8s, make_pool, tmp_path: Path
) -> None:
    store = await _store(tmp_path, ("s1", "pod-live"))
    try:
        _make_active(k8s, "pod-live", "s1")
        _make_active(k8s, "pod-stale", "s1")
        pool = await make_pool()
        ctx = SimpleNamespace(redis=redis, k8s=k8s, pool=pool, sessions=store)
        assert await release_stale_session_pods(ctx, grace_seconds=90) == 1  # type: ignore[arg-type]
        assert k8s.pod_labels(AGENTS_NS, "pod-stale")[LABEL_STATE] == "terminated"
        live = k8s.pod_labels(AGENTS_NS, "pod-live")
        assert live[LABEL_STATE] == "active" and live[LABEL_SESSION_ID] == "s1"
    finally:
        await store.close()


async def test_session_lookup_does_not_flip_to_a_second_pod_carrying_the_session(
    k8s, make_pool
) -> None:
    async def lookup(session_id: str) -> tuple[str, str] | None:
        return (AGENTS_NS, "pod-live") if session_id == "s1" else None

    _make_active(k8s, "pod-live", "s1")
    pool = await make_pool(session_pod_lookup=lookup)
    assert pool.cache.by_session("s1").name == "pod-live"
    # A late-landing claim patch labels a second pod, and a kubelet status update on it
    # arrives after the live pod's events.
    _make_active(k8s, "pod-stale", "s1")
    k8s.update_pod(AGENTS_NS, "pod-stale", lambda raw: raw["status"].update(podIP="10.9.9.9"))
    await k8s.settle()
    assert [p.name for p in pool.cache.session_pods("s1")] == ["pod-live", "pod-stale"]
    assert pool.cache.by_session("s1") is None, "ambiguous: the session record decides"
    for _ in range(3):
        found = await pool.get_session_pod("s1")
        assert found is not None and found.pod_name == "pod-live"
    # Once the stale pod is released the index answers on its own again.
    await pool.release_pod("s1", AGENTS_NS, AGENT, "pod-stale", "r1")
    await k8s.settle()
    assert pool.cache.by_session("s1").name == "pod-live"


async def test_without_a_session_record_an_ambiguous_session_finds_no_pod(k8s, make_pool) -> None:
    _make_active(k8s, "pod-a", "s1")
    _make_active(k8s, "pod-b", "s1")
    pool = await make_pool()
    assert await pool.get_session_pod("s1") is None


# ---------------------------------------------- canary waiters follow the spec


def _canary_spec(canary_image: str | None = "img:2", weight: int = 100) -> VoiceAgentSpec:
    return VoiceAgentSpec(
        image="img:1",
        scaling=ScalingSpec(minAgents=0, coldStartTimeoutSeconds=5),
        canary=(
            CanarySpec(revision="c1", weight=weight, image=canary_image) if canary_image else None
        ),
    )


async def _wait_demand(pool: Any, revision: str) -> None:
    await _until(lambda: [d["revision"] for d in pool.demand_snapshot()] == [revision])


@pytest.mark.parametrize("change", ["canary_removed", "canary_revised"])
async def test_a_canary_waiter_follows_a_canary_change_during_its_cold_start(
    k8s, make_pool, change: str
) -> None:
    from voiceplane_gateway.routes.public import _select_release_track

    spec = _canary_spec()
    canary_rev = compute_canary_revision(spec)
    target, track = _select_release_track(spec, canary_header="canary")
    assert (target, track) == (canary_rev, "canary")
    await k8s.upsert_agent(AGENT, spec)
    pool = await make_pool()
    claim = asyncio.create_task(
        pool.claim_pod(
            AGENTS_NS, AGENT, spec, "s-canary", target_revision=target, release_track=track
        )
    )
    try:
        await _wait_demand(pool, canary_rev)
        new_spec = _canary_spec(None if change == "canary_removed" else "img:3")
        new_rev = compute_canary_revision(new_spec) or compute_revision(new_spec)
        assert new_rev != canary_rev
        await k8s.upsert_agent(AGENT, new_spec)
        await _wait_demand(pool, new_rev)
        # The operator creates pods only for the new revision.
        k8s.add_pod(AGENTS_NS, "fresh", agent=AGENT, revision=new_rev)
        claimed = await asyncio.wait_for(claim, 3.0)
        assert claimed.pod_name == "fresh" and claimed.revision == new_rev
    finally:
        claim.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await claim


async def test_a_stable_waiter_with_a_canary_configured_follows_a_stable_rollout(
    k8s, make_pool
) -> None:
    from voiceplane_gateway.routes.public import _select_release_track

    spec = _canary_spec()
    target, track = _select_release_track(spec, canary_header="stable")
    assert (target, track) == (compute_revision(spec), "stable")
    await k8s.upsert_agent(AGENT, spec)
    pool = await make_pool()
    claim = asyncio.create_task(
        pool.claim_pod(
            AGENTS_NS, AGENT, spec, "s-stable", target_revision=target, release_track=track
        )
    )
    try:
        await _wait_demand(pool, target)
        rolled = spec.model_copy(update={"image": "img:1b"})
        await k8s.upsert_agent(AGENT, rolled)
        await _wait_demand(pool, compute_revision(rolled))
        k8s.add_pod(AGENTS_NS, "stable-new", agent=AGENT, revision=compute_revision(rolled))
        claimed = await asyncio.wait_for(claim, 3.0)
        assert claimed.revision == compute_revision(rolled)
    finally:
        claim.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await claim


async def test_a_bare_target_revision_stays_pinned(k8s, make_pool) -> None:
    spec = _canary_spec()
    await k8s.upsert_agent(AGENT, spec)
    pool = await make_pool()
    claim = asyncio.create_task(
        pool.claim_pod(AGENTS_NS, AGENT, spec, "s-pinned", target_revision="pinned-rev")
    )
    try:
        await _wait_demand(pool, "pinned-rev")
        await k8s.upsert_agent(AGENT, _canary_spec(None))
        await asyncio.sleep(1.2)  # at least one re-check of the spec
        assert [d["revision"] for d in pool.demand_snapshot()] == ["pinned-rev"]
    finally:
        claim.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await claim


# -------------------------------------------- maxDuration watchdog grace margin


def _active_pod(started_at: float, state: PodState = PodState.ACTIVE) -> PodSnapshot:
    return PodSnapshot(
        name="bot-call",
        namespace=AGENTS_NS,
        revision="r1",
        state=state,
        phase="Running",
        ready=True,
        pod_ip="10.0.0.1",
        session_id="s1",
        session_started_at=started_at,
        drain_started_at=started_at if state == PodState.DRAINING else None,
    )


@pytest.mark.parametrize("state", [PodState.ACTIVE, PodState.DRAINING])
def test_the_watchdog_lets_the_runner_time_out_first(state: PodState) -> None:
    spec = VoiceAgentSpec(
        image="img:1",
        scaling=ScalingSpec(minAgents=0, maxAgents=3),
        session=SessionSpec(maxDurationSeconds=600, drainGracePeriodSeconds=3600),
    )
    pods = [_active_pod(1000.0, state)]
    # Claimed at 1000, client connected 45 s later: the runner's own timer ends the call at
    # 1645 and its flush and callback can take ~100 s more. The pod must survive that.
    plan = plan_reconciliation(spec=spec, pods=pods, now=1000.0 + 600 + 45 + 100)
    assert plan.pods_to_delete == []
    assert MAX_DURATION_WATCHDOG_GRACE_SECONDS >= 45 + 100
    # A runner that hung past that is still killed (the backstop), with the short grace.
    late = 1000.0 + 600 + MAX_DURATION_WATCHDOG_GRACE_SECONDS + 1
    plan = plan_reconciliation(spec=spec, pods=pods, now=late)
    assert plan.pods_to_delete == ["bot-call"]
    assert plan.pods_to_delete_grace_seconds["bot-call"] <= 15


# ---------------------------------------- only the agent's own pods are claimable


async def test_a_look_alike_pod_without_the_agents_owner_reference_is_never_claimed(
    k8s, make_pool
) -> None:
    from voiceplane_gateway.pool_manager import ColdStartTimeoutError

    spec = VoiceAgentSpec(image="img:1", scaling=ScalingSpec(minAgents=0))
    rev = compute_revision(spec)
    await k8s.upsert_agent(AGENT, spec)
    object.__setattr__(spec.scaling, "coldStartTimeoutSeconds", 1)  # below the API minimum
    # A tenant-made pod labelled exactly like a warm agent pod: none, or a wrong, owner uid.
    k8s.add_pod(AGENTS_NS, "fake-unowned", agent=AGENT, revision=rev)
    k8s.update_pod(AGENTS_NS, "fake-unowned", lambda raw: raw["metadata"].pop("ownerReferences"))
    k8s.add_pod(AGENTS_NS, "fake-other-uid", agent=AGENT, revision=rev)
    k8s.update_pod(
        AGENTS_NS,
        "fake-other-uid",
        lambda raw: raw["metadata"]["ownerReferences"][0].update(uid="uid-someone-else"),
    )
    pool = await make_pool()
    with pytest.raises(ColdStartTimeoutError):
        await pool.claim_pod(AGENTS_NS, AGENT, spec, "s-attack")
    assert k8s.pod_labels(AGENTS_NS, "fake-unowned")[LABEL_STATE] == "warm"
    assert k8s.pod_labels(AGENTS_NS, "fake-other-uid")[LABEL_STATE] == "warm"
    # The Operator's pod, owned by the VoiceAgent's uid, is claimed.
    k8s.add_pod(AGENTS_NS, "real", agent=AGENT, revision=rev)
    await k8s.settle()
    claimed = await pool.claim_pod(AGENTS_NS, AGENT, spec, "s-real")
    assert claimed.pod_name == "real"


async def test_an_unknown_agent_uid_matches_no_pod(k8s, make_pool) -> None:
    k8s.add_pod(AGENTS_NS, "p1", agent=AGENT, revision="r1")
    pool = await make_pool()
    assert pool.cache.warm_candidates(AGENTS_NS, AGENT, "r1", owner_uid=None) == []
    assert pool.cache.warm_candidates(AGENTS_NS, AGENT, "r1", owner_uid="uid-x") == []
    owner = f"uid-{AGENTS_NS}-{AGENT}"
    assert [
        p.name for p in pool.cache.warm_candidates(AGENTS_NS, AGENT, "r1", owner_uid=owner)
    ] == ["p1"]


async def test_the_agent_uid_is_cached_from_the_spec_read() -> None:
    reads: list[str] = []

    async def get_namespaced_custom_object(**kw: Any) -> dict[str, Any]:
        reads.append(kw["name"])
        return {
            "metadata": {"name": kw["name"], "namespace": AGENTS_NS, "uid": "uid-real"},
            "spec": {"image": "img:1"},
        }

    cp = _control_plane(SimpleNamespace())
    cp._custom = SimpleNamespace(get_namespaced_custom_object=get_namespaced_custom_object)
    cp.agent_cache_ttl, cp._agent_cache, cp._agent_uids = 2.0, {}, {}
    await cp.get_agent_cached(AGENT, namespace=AGENTS_NS)
    assert await cp.get_agent_uid_cached(AGENT, namespace=AGENTS_NS) == "uid-real"
    assert reads == [AGENT], "the claim's uid check costs no extra request"
