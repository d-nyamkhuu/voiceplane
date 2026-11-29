"""Regression tests for the 2026-11-28 operator review fixes.

Covers M-12, M-13, M-14, M-15, M-16, M-17, M-18, L-9, L-10, and L-11.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import fakeredis.aioredis
import kopf
import pytest
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_common.constants import (
    LABEL_STATE,
    LABEL_TENANT_NAMESPACE,
    PodState,
    ReusePolicy,
)
from voiceplane_common.crd import (
    CanarySpec,
    ScalingSpec,
    SessionSpec,
    VoiceAgentSpec,
    compute_canary_revision,
    compute_revision,
)
from voiceplane_common.state import (
    agent_active_set_key,
    agent_canary_revision_key,
    agent_revision_key,
    warm_pool_key,
)
from voiceplane_operator import host_network as hn
from voiceplane_operator import main
from voiceplane_operator.host_network import (
    HOST_NETWORK_TENANT_POLICY,
    HostNetworkPolicySync,
    node_addresses,
)
from voiceplane_operator.leader import LeaseLeaderElector
from voiceplane_operator.reconciler import PodSnapshot, plan_reconciliation
from voiceplane_operator.redis_sync import OperatorRedisSync

NS = "tenant-a"
AGENT = "bot"
UID = "agent-uid-1"
IMAGE = "ghcr.io/acme/bot:1"


def _api_error(status: int) -> ApiException:
    return ApiException(status=status, reason=f"HTTP {status}")


class FakePod:
    def __init__(
        self,
        name: str,
        state: PodState,
        revision: str,
        *,
        phase: str = "Running",
        ready: bool = True,
        ip: str | None = "10.0.0.9",
        rv: str = "1",
        deleting: bool = False,
        session_id: str | None = None,
        session_started_at: float | None = None,
        drain_started_at: float | None = None,
        exit_code: int | None = None,
    ) -> None:
        self.labels: dict[str, str] = {
            "app.kubernetes.io/managed-by": "voiceplane-operator",
            "voiceplane.io/agent": AGENT,
            "voiceplane.io/revision": revision,
            LABEL_STATE: state.value,
        }
        if session_id:
            self.labels["voiceplane.io/session-id"] = session_id
        self.annotations: dict[str, str] = {"voiceplane.io/runner-port": "8080"}
        if session_started_at is not None:
            self.annotations["voiceplane.io/session-started-at"] = str(session_started_at)
        if drain_started_at is not None:
            self.annotations["voiceplane.io/drain-started-at"] = str(drain_started_at)
        self.phase = phase
        self.ready = ready
        self.ip = ip
        self.deleting = deleting
        self.exit_code = exit_code
        self.metadata = SimpleNamespace(
            name=name,
            resource_version=rv,
            owner_references=[SimpleNamespace(uid=UID, kind="VoiceAgent")],
        )

    def to_dict(self) -> dict[str, Any]:
        statuses = []
        if self.exit_code is not None:
            statuses = [{"state": {"terminated": {"reason": "Error", "exit_code": self.exit_code}}}]
        meta: dict[str, Any] = {
            "name": self.metadata.name,
            "namespace": NS,
            "labels": dict(self.labels),
            "annotations": dict(self.annotations),
        }
        if self.deleting:
            meta["deletion_timestamp"] = "2026-11-28T00:00:00Z"
        return {
            "metadata": meta,
            "status": {
                "phase": self.phase,
                "pod_ip": self.ip,
                "conditions": [{"type": "Ready", "status": "True" if self.ready else "False"}],
                "container_statuses": statuses,
            },
        }


class FakeCore:
    def __init__(self) -> None:
        self.pods: dict[str, FakePod] = {}
        self.created: list[dict[str, Any]] = []
        self.delete_bodies: dict[str, Any] = {}
        self.deleted: list[str] = []

    def add(self, pod: FakePod) -> FakePod:
        self.pods[pod.metadata.name] = pod
        return pod

    async def list_namespaced_pod(self, namespace: str, label_selector: str, **_kw: Any) -> Any:
        return SimpleNamespace(items=[copy.deepcopy(p) for p in self.pods.values()])

    async def patch_namespaced_pod(self, name: str, namespace: str, body: Any, **_kw: Any) -> None:
        pod = self.pods.get(name)
        if pod is None:
            raise _api_error(404)
        for op in body:
            key = op["path"].rsplit("/", 1)[-1].replace("~1", "/").replace("~0", "~")
            if op["op"] == "test" and pod.labels.get(key) != op["value"]:
                raise _api_error(422)
        for op in body:
            key = op["path"].rsplit("/", 1)[-1].replace("~1", "/").replace("~0", "~")
            target = pod.labels if "/labels/" in op["path"] else pod.annotations
            if op["op"] in ("replace", "add"):
                target[key] = op["value"]

    async def delete_namespaced_pod(
        self, name: str, namespace: str, body: Any = None, **_kw: Any
    ) -> None:
        self.delete_bodies[name] = body
        self.deleted.append(name)
        if name not in self.pods:
            raise _api_error(404)
        del self.pods[name]

    async def create_namespaced_pod(self, namespace: str, body: dict[str, Any], **_kw: Any) -> None:
        self.created.append(body)


class FakeCustom:
    def __init__(self) -> None:
        self.status_patches: list[dict[str, Any]] = []
        self.object_patches: list[tuple[str, str, dict[str, Any]]] = []

    async def patch_namespaced_custom_object_status(self, **kw: Any) -> None:
        self.status_patches.append(kw["body"]["status"])

    async def patch_namespaced_custom_object(self, **kw: Any) -> None:
        self.object_patches.append((kw["namespace"], kw["name"], kw["body"]))


@pytest.fixture
async def op(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SimpleNamespace]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    core, custom = FakeCore(), FakeCustom()
    monkeypatch.setattr(main, "_core_v1", core)
    monkeypatch.setattr(main, "_custom_api", custom)
    monkeypatch.setattr(main, "_redis", redis)
    monkeypatch.setattr(main, "_redis_sync", OperatorRedisSync(redis))
    monkeypatch.setattr(main, "_leader_elector", None)
    monkeypatch.setattr(main, "_host_network", None)
    monkeypatch.setattr(main, "_queue", None)
    monkeypatch.setattr(main, "_demand_task", None)
    monkeypatch.setattr(main, "_periodic_reconcile_task", None)
    monkeypatch.setattr(main, "_host_network_task", None)
    monkeypatch.setattr(main.operator_config, "require_network_policy", False)
    monkeypatch.setattr(main.operator_config, "internal_auth_secret", "x" * 32)
    for name in (
        "_agents",
        "_reconcile_locks",
        "_last_patched_status",
        "_crash_backoff",
        "_retry_delays",
    ):
        monkeypatch.setattr(main, name, {})
    for name in ("_dirty", "_queued", "_deleted_agents"):
        monkeypatch.setattr(main, name, set())
    monkeypatch.setattr(main, "_workers", [])
    yield SimpleNamespace(core=core, custom=custom, redis=redis)
    for task in (main._demand_task, main._periodic_reconcile_task, main._host_network_task):
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    for task in main._workers:
        task.cancel()
    await asyncio.gather(*main._workers, return_exceptions=True)
    await redis.aclose()


# ------------------------------------------------------------------------- M-12


async def test_m12_canary_pods_roll_when_inherited_stable_settings_change(op: Any) -> None:
    """Rotating a Secret, bumping rolloutNonce, or changing inherited fields rolls canary pods."""
    base_spec = VoiceAgentSpec(
        image=IMAGE,
        scaling=ScalingSpec(minAgents=2, maxAgents=10),
        secretDigests={"ai-keys": "aaa111"},
        canary=CanarySpec(revision="v2canary", weight=50, image="ghcr.io/acme/bot:2"),
    )
    old_stable_rev = compute_revision(base_spec)
    old_canary_rev = compute_canary_revision(base_spec)
    assert old_canary_rev is not None
    assert old_canary_rev != "v2canary"  # derived from canary revision + materialized canary pod

    # Rotate secretDigests on the stable spec while spec.canary.revision stays "v2canary".
    rotated_spec = base_spec.model_copy(update={"secretDigests": {"ai-keys": "bbb222"}})
    new_stable_rev = compute_revision(rotated_spec)
    new_canary_rev = compute_canary_revision(rotated_spec)
    assert new_stable_rev != old_stable_rev
    assert new_canary_rev is not None and new_canary_rev != old_canary_rev

    # Bumping rolloutNonce also changes canary revision.
    restarted_spec = base_spec.model_copy(update={"rolloutNonce": "restart-1"})
    assert compute_canary_revision(restarted_spec) != old_canary_rev

    # Reconciling with old canary warm & active pods drains active and recycles warm.
    op.core.add(FakePod("canary-warm-old", PodState.WARM, old_canary_rev))
    op.core.add(FakePod("canary-active-old", PodState.ACTIVE, old_canary_rev, session_id="s1"))
    op.core.add(FakePod("stable-warm-old", PodState.WARM, old_stable_rev))

    status = await main.reconcile_agent(
        name=AGENT, namespace=NS, spec_dict=rotated_spec.model_dump(mode="json"), uid=UID
    )
    assert status is not None
    assert status["currentRevision"] == new_stable_rev
    assert status["canaryRevision"] == new_canary_rev
    assert "canary-warm-old" in op.core.deleted
    assert "stable-warm-old" in op.core.deleted
    assert op.core.pods["canary-active-old"].labels[LABEL_STATE] == PodState.DRAINING.value
    assert await op.redis.get(agent_canary_revision_key(NS, AGENT)) == new_canary_rev
    created_revs = {p["metadata"]["labels"]["voiceplane.io/revision"] for p in op.core.created}
    assert new_canary_rev in created_revs
    assert new_stable_rev in created_revs


# ------------------------------------------------------------------------- M-13


async def test_m13_deleting_active_and_draining_pods_count_against_max_agents_and_bound_grace(
    op: Any,
) -> None:
    """Deleting ACTIVE/DRAINING pods stay in occupied & Redis active set; expired drain deletes
    use a short gracePeriodSeconds instead of running a second full drainGracePeriodSeconds."""
    spec = VoiceAgentSpec(
        image=IMAGE,
        scaling=ScalingSpec(minAgents=1, maxAgents=1),
        session=SessionSpec(maxDurationSeconds=3600, drainGracePeriodSeconds=600),
    )
    rev = compute_revision(spec)

    # 1. A pod already marked deleting=True (Running, DRAINING) still occupies the maxAgents=1 slot.
    plan_deleting = plan_reconciliation(
        spec=spec,
        pods=[
            PodSnapshot(
                name="p-del",
                namespace=NS,
                revision="oldrev",
                state=PodState.DRAINING,
                phase="Running",
                ready=False,
                deleting=True,
                drain_started_at=100.0,
            )
        ],
        now=1000.0,
    )
    assert plan_deleting.counts.draining == 1
    assert plan_deleting.pods_to_create == 0, "must not overshoot maxAgents while deleting pod runs"

    # Once the deleting pod reaches Failed/Succeeded, capacity is freed.
    plan_exited = plan_reconciliation(
        spec=spec,
        pods=[
            PodSnapshot(
                name="p-del",
                namespace=NS,
                revision="oldrev",
                state=PodState.DRAINING,
                phase="Succeeded",
                ready=False,
                deleting=True,
            )
        ],
        now=1000.0,
    )
    assert plan_exited.counts.draining == 0
    assert plan_exited.pods_to_create == 1

    # 2. On the pass where drainGracePeriodSeconds expires, operator deletes with short grace
    # AND keeps the pod in occupied & Redis active set until it exits.
    op.core.add(
        FakePod(
            "p-expired",
            PodState.DRAINING,
            "oldrev",
            session_id="sess-live",
            session_started_at=100.0,
            drain_started_at=100.0,
        )
    )
    await op.redis.sadd(agent_active_set_key(NS, AGENT), "p-expired")
    await main._redis_sync.mark_active_hydrated(NS, AGENT)

    status = await main.reconcile_agent(
        name=AGENT, namespace=NS, spec_dict=spec.model_dump(mode="json"), uid=UID
    )
    assert status is not None
    assert "p-expired" in op.core.deleted
    delete_opts = op.core.delete_bodies["p-expired"]
    assert delete_opts is not None
    assert delete_opts.grace_period_seconds is not None
    assert 1 <= delete_opts.grace_period_seconds <= 15
    assert delete_opts.grace_period_seconds < spec.session.drainGracePeriodSeconds
    assert op.core.created == [], "no replacement spawned above maxAgents before pod exits"
    assert await op.redis.sismember(agent_active_set_key(NS, AGENT), "p-expired")

    # 3. On the next pass while the pod is still deleting=True & Running, Redis keeps it too.
    op.core.add(
        FakePod(
            "p-expired",
            PodState.DRAINING,
            "oldrev",
            deleting=True,
            session_id="sess-live",
            drain_started_at=100.0,
        )
    )
    await main.reconcile_agent(
        name=AGENT, namespace=NS, spec_dict=spec.model_dump(mode="json"), uid=UID
    )
    assert op.core.created == []
    assert await op.redis.sismember(agent_active_set_key(NS, AGENT), "p-expired")

    # 4. Once the pod disappears, capacity frees up and Redis active set evicts it.
    op.core.pods.clear()
    await main.reconcile_agent(
        name=AGENT, namespace=NS, spec_dict=spec.model_dump(mode="json"), uid=UID
    )
    assert len(op.core.created) == 1
    assert op.core.created[0]["metadata"]["labels"]["voiceplane.io/revision"] == rev
    assert not await op.redis.sismember(agent_active_set_key(NS, AGENT), "p-expired")


# ------------------------------------------------------------------------- M-14


class _StrictHostNetCluster:
    """Cluster stand-in with read_namespace and hooks to reproduce sync_once/ensure races."""

    def __init__(self) -> None:
        self.nodes = [
            {
                "metadata": {"name": "n1"},
                "status": {"addresses": [{"type": "InternalIP", "address": "10.0.0.1"}]},
            }
        ]
        # name -> (labels, phase)
        self.namespaces: dict[str, tuple[dict[str, str], str]] = {
            "tenant-a": ({LABEL_TENANT_NAMESPACE: "true"}, "Active"),
            "non-tenant": ({}, "Active"),
            "tenant-term": ({LABEL_TENANT_NAMESPACE: "true"}, "Terminating"),
        }
        self.policies: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[str] = []
        self.on_list_policies: Any = None
        self.api_client = SimpleNamespace(sanitize_for_serialization=lambda o: o)

    async def list_node(self, **_kw: Any) -> Any:
        return {"items": copy.deepcopy(self.nodes)}

    async def list_cluster_custom_object(self, **_kw: Any) -> Any:
        raise _api_error(404)

    async def read_namespace(self, name: str, **_kw: Any) -> Any:
        if name not in self.namespaces:
            raise _api_error(404)
        labels, phase = self.namespaces[name]
        return SimpleNamespace(
            metadata=SimpleNamespace(name=name, labels=dict(labels)),
            status=SimpleNamespace(phase=phase),
        )

    async def list_namespace(self, label_selector: str, **_kw: Any) -> Any:
        self.calls.append("list_namespace")
        items = [
            SimpleNamespace(
                metadata=SimpleNamespace(name=n, labels=dict(lbls)),
                status=SimpleNamespace(phase=ph),
            )
            for n, (lbls, ph) in self.namespaces.items()
            if lbls.get(LABEL_TENANT_NAMESPACE) == "true"
        ]
        return SimpleNamespace(items=items)

    def _obj(self, body: dict[str, Any]) -> Any:
        md = body["metadata"]
        return SimpleNamespace(
            metadata=SimpleNamespace(
                name=md["name"],
                namespace=md["namespace"],
                labels=md.get("labels"),
                annotations=md.get("annotations"),
                resource_version=md.get("resourceVersion", "1"),
                owner_references=None,
            )
        )

    async def list_network_policy_for_all_namespaces(self, label_selector: str, **_kw: Any) -> Any:
        self.calls.append("list_policies")
        res = SimpleNamespace(items=[self._obj(b) for b in self.policies.values()])
        if self.on_list_policies is not None:
            cb, self.on_list_policies = self.on_list_policies, None
            await cb()
        return res

    async def read_namespaced_network_policy(self, name: str, namespace: str, **_kw: Any) -> Any:
        if (namespace, name) not in self.policies:
            raise _api_error(404)
        return self._obj(self.policies[(namespace, name)])

    async def create_namespaced_network_policy(self, namespace: str, body: Any, **_kw: Any) -> None:
        key = (namespace, body["metadata"]["name"])
        if key in self.policies:
            raise _api_error(409)
        self.calls.append(f"create {namespace}")
        stored = copy.deepcopy(body)
        stored["metadata"]["resourceVersion"] = "1"
        self.policies[key] = stored

    async def replace_namespaced_network_policy(
        self, name: str, namespace: str, body: Any, **_kw: Any
    ) -> None:
        self.calls.append(f"replace {namespace}")
        stored = copy.deepcopy(body)
        stored["metadata"]["resourceVersion"] = "2"
        self.policies[(namespace, name)] = stored

    async def delete_namespaced_network_policy(self, name: str, namespace: str, **_kw: Any) -> None:
        self.calls.append(f"delete {namespace}")
        self.policies.pop((namespace, name), None)


async def test_m14_host_network_race_non_tenant_cache_reset_and_lock_pruning(op: Any) -> None:
    cluster = _StrictHostNetCluster()
    sync = HostNetworkPolicySync(
        skeletons={
            "tenant": {
                "podSelector": {"matchLabels": {"a": "b"}},
                "egress": [{"ports": [{"port": 7880}]}],
            }
        },
        release_namespace="voiceplane-system",
        operator_deployment=None,
        is_leader=lambda: True,
    )
    sync._core = sync._net = sync._custom = sync._apps = cluster  # type: ignore[assignment]

    # 1. Non-tenant and terminating namespaces are skipped (no flapping with sync_once).
    await sync.ensure_tenant_namespace("non-tenant")
    await sync.ensure_tenant_namespace("tenant-term")
    await sync.ensure_tenant_namespace("does-not-exist")
    assert cluster.policies == {}

    # 2. Race: while sync_once runs, a brand-new tenant namespace appears and
    # ensure_tenant_namespace creates its policy right after _owned_policies() returns.
    # Because _owned_policies() runs BEFORE _desired(), the new policy must NOT be deleted.
    async def create_concurrent_tenant() -> None:
        cluster.namespaces["tenant-brand-new"] = ({LABEL_TENANT_NAMESPACE: "true"}, "Active")
        await sync.ensure_tenant_namespace("tenant-brand-new")

    cluster.on_list_policies = create_concurrent_tenant
    assert await sync.sync_once()
    assert cluster.calls.index("list_policies") < cluster.calls.index("list_namespace")
    assert ("tenant-brand-new", HOST_NETWORK_TENANT_POLICY) in cluster.policies
    assert "delete tenant-brand-new" not in cluster.calls

    # 3. _ns_locks are pruned for removed namespaces.
    assert "non-tenant" not in sync._ns_locks
    assert "tenant-term" not in sync._ns_locks
    del cluster.namespaces["tenant-brand-new"]
    assert await sync.sync_once()
    assert "tenant-brand-new" not in sync._ns_locks
    assert "tenant-brand-new" not in sync._tenant_applied

    # 4. Leadership gain resets _tenant_applied and cidrs via _on_leadership_change.
    main._host_network = sync
    assert "tenant-a" in sync._tenant_applied
    assert sync.cidrs is not None
    main._on_leadership_change(True)
    assert sync._tenant_applied == {}
    assert sync.cidrs is None


# ------------------------------------------------------------------------- M-15


def test_m15_crash_backoff_does_not_overflow_after_1024_failures(op: Any) -> None:
    key = (NS, AGENT)
    rev = "rev1234567"
    main._crash_backoff[key] = {
        rev: main._CrashBackoff(failures=1024, until_monotonic=0.0, reason="prev")
    }
    snap = PodSnapshot(
        name="p-crash",
        namespace=NS,
        revision=rev,
        state=PodState.PENDING,
        phase="Failed",
        ready=False,
        exit_reason="Error (exit code 1)",
    )
    # 1025th failure used to evaluate 2 ** 1024 * float -> OverflowError.
    main._update_crash_backoff(key, [snap], set(), {rev})
    entry = main._crash_backoff[key][rev]
    assert entry.failures == 1025
    rem = main._crash_backoff_remaining(key, rev)
    assert rem is not None
    assert rem[0] <= main.operator_config.crash_backoff_max_seconds + 0.1


# ------------------------------------------------------------------------- M-16


async def test_m16_on_agent_deleted_serializes_with_in_flight_reconcile_and_drops_lock(
    op: Any,
) -> None:
    spec_dict = {"image": IMAGE, "scaling": {"minAgents": 1}}
    rev = compute_revision(VoiceAgentSpec.model_validate(spec_dict))
    key = (NS, AGENT)
    main._agents[key] = main._AgentRef(spec=spec_dict, uid=UID, generation=1)
    main._dirty.add(key)

    entered_list = asyncio.Event()
    resume_list = asyncio.Event()
    orig_list = op.core.list_namespaced_pod

    async def slow_list(*a: Any, **kw: Any) -> Any:
        entered_list.set()
        await resume_list.wait()
        return await orig_list(*a, **kw)

    op.core.list_namespaced_pod = slow_list

    reconcile_task = asyncio.create_task(main._run_reconcile(NS, AGENT))
    await asyncio.wait_for(entered_list.wait(), timeout=2.0)
    assert main._agent_lock(NS, AGENT).locked()

    # Delete arrives while _run_reconcile holds the lock (with empty status dict!).
    delete_task = asyncio.create_task(main.on_agent_deleted(NS, AGENT, {}, uid=UID))
    await asyncio.sleep(0.02)
    assert not delete_task.done(), "on_agent_deleted must wait for the per-agent lock"

    resume_list.set()
    await asyncio.wait_for(asyncio.gather(reconcile_task, delete_task), timeout=3.0)

    # Lock removed (no leak), no Redis keys resurrected, no pods created, gauge series removed.
    assert key not in main._reconcile_locks
    assert key in main._deleted_agents
    assert op.core.created == []
    assert not await op.redis.exists(agent_revision_key(NS, AGENT))
    assert not await op.redis.exists(warm_pool_key(NS, AGENT, rev))
    # Verify POOL_GAUGE has no residual series for this deleted agent.
    samples = [
        s
        for metric in main.POOL_GAUGE.collect()
        for s in metric.samples
        if s.labels.get("namespace") == NS and s.labels.get("agent") == AGENT
    ]
    assert samples == []


# ------------------------------------------------------------------------- M-17


async def test_m17_no_kopf_finalizer_handlers_and_leader_only_periodic_task(
    op: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. No Kopf handler requires a finalizer (no @kopf.timer).
    reg = kopf.get_default_registry()
    assert reg._spawning.get_all_handlers() == []
    for sub in (reg._watching, reg._changing, reg._spawning):
        for h in sub.get_all_handlers():
            assert not getattr(h, "requires_finalizer", False)

    # 2. Periodic loop queues non-deleting agents ONLY when leader.
    leader_state = SimpleNamespace(is_leader=False)
    monkeypatch.setattr(main, "_leader_elector", leader_state)
    monkeypatch.setattr(main.operator_config, "reconcile_interval_seconds", 5.0)
    monkeypatch.setattr(main, "_timer_initial_delay", lambda: 0.0)
    main._agents[(NS, "a1")] = main._AgentRef(spec={"image": IMAGE}, uid="u1", generation=1)
    main._agents[(NS, "a2")] = main._AgentRef(
        spec={"image": IMAGE}, uid="u2", generation=1, deleting=True
    )

    real_sleep = asyncio.sleep
    sleeps = 0

    async def fast_sleep(_delay: float) -> None:
        nonlocal sleeps
        sleeps += 1
        if sleeps == 2:
            leader_state.is_leader = True
        elif sleeps >= 3:
            raise asyncio.CancelledError
        await real_sleep(0)

    monkeypatch.setattr(main.asyncio, "sleep", fast_sleep)
    with pytest.raises(asyncio.CancelledError):
        await main._periodic_reconcile_loop()

    assert (NS, "a1") in main._dirty
    assert (NS, "a2") not in main._dirty

    # 3. Standby does NOT strip legacy Kopf finalizer; leader DOES strip it.
    monkeypatch.setattr(main.asyncio, "sleep", real_sleep)
    leader_state.is_leader = False
    event_with_finalizer = {
        "type": "MODIFIED",
        "object": {
            "metadata": {
                "name": AGENT,
                "namespace": NS,
                "uid": UID,
                "generation": 1,
                "finalizers": [main._LEGACY_KOPF_FINALIZER, "other.example/keep"],
            },
            "spec": {"image": IMAGE},
        },
    }
    await main.on_agent_event(event=event_with_finalizer)
    assert op.custom.object_patches == []

    leader_state.is_leader = True
    await main.on_agent_event(event=event_with_finalizer)
    assert op.custom.object_patches == [
        (NS, AGENT, {"metadata": {"finalizers": ["other.example/keep"]}})
    ]


# ------------------------------------------------------------------------- M-18


async def test_m18_operator_prunes_ghost_warm_pods_even_when_no_warm_pods_remain(op: Any) -> None:
    spec_dict = {"image": IMAGE, "scaling": {"minAgents": 0, "maxAgents": 5}}
    rev = compute_revision(VoiceAgentSpec.model_validate(spec_dict))

    # Ghost warm pod left in Redis after out-of-band pod deletion (0 live warm pods in K8s).
    await op.redis.sadd(warm_pool_key(NS, AGENT, rev), "ghost-pod-1", "ghost-pod-2")
    await main.reconcile_agent(name=AGENT, namespace=NS, spec_dict=spec_dict, uid=UID)
    assert await op.redis.smembers(warm_pool_key(NS, AGENT, rev)) == set()

    # With a mix of live warm, newly promoted pending, Cooldown active, and ghost pods:
    cd_spec = {
        "image": IMAGE,
        "scaling": {"minAgents": 2, "maxAgents": 5, "reusePolicy": ReusePolicy.COOLDOWN.value},
    }
    cd_rev = compute_revision(VoiceAgentSpec.model_validate(cd_spec))
    op.core.add(FakePod("live-warm", PodState.WARM, cd_rev))
    op.core.add(FakePod("newly-ready", PodState.PENDING, cd_rev))
    op.core.add(FakePod("cooldown-active", PodState.ACTIVE, cd_rev, session_id="s-cd"))
    await op.redis.sadd(
        warm_pool_key(NS, AGENT, cd_rev),
        "live-warm",
        "cooldown-active",  # e.g., returned to WARM right after LIST
        "ghost-pod-3",
    )
    await main.reconcile_agent(name=AGENT, namespace=NS, spec_dict=cd_spec, uid=UID)
    remaining = await op.redis.smembers(warm_pool_key(NS, AGENT, cd_rev))
    assert "ghost-pod-3" not in remaining
    assert {"live-warm", "newly-ready", "cooldown-active"} <= remaining


# -------------------------------------------------------------------------- L-9


async def test_l9_capped_pod_creates_report_actual_created_pending_count(
    op: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main.operator_config, "max_pod_creates_per_pass", 4)
    monkeypatch.setattr(main.operator_config, "pod_create_concurrency", 2)
    spec_dict = {"image": IMAGE, "scaling": {"minAgents": 10, "maxAgents": 20}}

    status = await main.reconcile_agent(name=AGENT, namespace=NS, spec_dict=spec_dict, uid=UID)
    assert status is not None
    assert len(op.core.created) == 4
    assert status["counts"]["pending"] == 4
    assert status["counts"]["total"] == 4
    assert (NS, AGENT) in main._dirty


# -------------------------------------------------------------------- L-10 & L-11


async def test_l10_leader_recovery_after_local_lease_lapse_fires_on_change() -> None:
    lease = SimpleNamespace(
        spec=SimpleNamespace(
            holder_identity="op-1",
            renew_time=datetime.now(UTC),
            lease_duration_seconds=15,
            acquire_time=datetime.now(UTC),
        )
    )

    class _Api:
        async def read_namespaced_lease(self, **_kw: Any) -> Any:
            return lease

        async def replace_namespaced_lease(self, **_kw: Any) -> Any:
            return lease

    changes: list[bool] = []
    elector = LeaseLeaderElector(
        identity="op-1", lease_duration_seconds=15, on_change=changes.append
    )
    elector._coord_api = _Api()  # type: ignore[assignment]

    assert await elector.try_acquire_or_renew() is True
    elector._notify()
    assert changes == [True]

    # Simulate local monotonic expiry while _reported_leader stays True (no intermediate _notify).
    elector._lease_expires_monotonic -= 30.0
    assert elector.is_leader is False

    # Renew succeeds: must fire on_change(True) again so catch-up reconcile runs!
    assert await elector.try_acquire_or_renew() is True
    elector._notify()
    assert changes == [True, True]


async def test_l11_standby_records_observed_time_after_read_rpc(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Slow read_namespaced_lease latency must not shave seconds off the standby wait."""
    clock = [100.0]

    def fake_monotonic() -> float:
        return clock[0]

    monkeypatch.setattr("voiceplane_operator.leader.time.monotonic", fake_monotonic)

    lease = SimpleNamespace(
        spec=SimpleNamespace(
            holder_identity="op-1",
            renew_time=datetime.now(UTC),
            lease_duration_seconds=15,
            acquire_time=datetime.now(UTC),
        )
    )

    class _SlowApi:
        replaced = 0

        async def read_namespaced_lease(self, **_kw: Any) -> Any:
            # First read takes 4.5s; second read starts at 116.0 and finishes at 120.5.
            clock[0] += 4.5
            return lease

        async def replace_namespaced_lease(self, **_kw: Any) -> Any:
            self.replaced += 1
            return lease

    api = _SlowApi()
    standby = LeaseLeaderElector(identity="op-2", lease_duration_seconds=15)
    standby._coord_api = api  # type: ignore[assignment]

    # First read: started at 100.0, finished at 104.5 -> _observed_at_monotonic must be 104.5.
    assert await standby.try_acquire_or_renew() is False
    assert standby._observed_at_monotonic == 104.5

    # Advance to 116.0 (only 11.5s since 104.5, though 16.0s since 100.0!): must NOT take over!
    clock[0] = 116.0
    assert await standby.try_acquire_or_renew() is False
    assert api.replaced == 0

    # Advance to 120.0 (15.5s strictly after 104.5): now takeover is allowed.
    clock[0] = 120.0
    assert await standby.try_acquire_or_renew() is True
    assert api.replaced == 1


def test_l11_external_ip_only_node_fallback() -> None:
    ext_only_node = {
        "metadata": {"name": "vps-node", "annotations": {}},
        "status": {
            "addresses": [
                {"type": "Hostname", "address": "vps-node"},
                {"type": "ExternalIP", "address": "198.51.100.42"},
            ]
        },
    }
    assert node_addresses(ext_only_node) == {"198.51.100.42/32"}

    # When InternalIP IS present, ExternalIP is still NOT added.
    both_node = {
        "metadata": {"name": "cloud-node", "annotations": {}},
        "status": {
            "addresses": [
                {"type": "InternalIP", "address": "10.20.0.5"},
                {"type": "ExternalIP", "address": "198.51.100.42"},
            ]
        },
    }
    assert node_addresses(both_node) == {"10.20.0.5/32"}
    assert hn.discover_cidrs([ext_only_node, both_node]) == {"198.51.100.42/32", "10.20.0.5/32"}
