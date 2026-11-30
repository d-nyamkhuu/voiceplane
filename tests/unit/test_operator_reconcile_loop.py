"""Operator reconcile loop: conditional state labels, scale-down, pod revisions, canary
ConfigMap names, per-pod errors, bounded pod creates, crash backoff, the status cache and
leadership, API timeouts, the scheduler, startup listing and host-network policy sync.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import kopf
import pytest
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_common.constants import (
    LABEL_STATE,
    PodState,
    canary_code_configmap_name,
    code_configmap_name,
    legacy_canary_code_configmap_name,
)
from voiceplane_common.crd import (
    VoiceAgentSpec,
    build_canary_pod_spec,
    compute_canary_revision,
    compute_revision,
)
from voiceplane_operator import host_network as hn
from voiceplane_operator import main
from voiceplane_operator.host_network import HostNetworkPolicySync
from voiceplane_operator.pod_builder import build_agent_pod_manifest
from voiceplane_operator.reconciler import PodSnapshot, plan_reconciliation

NS = "tenant-a"
AGENT = "bot"
UID = "agent-uid"
IMAGE = "ghcr.io/acme/bot:1"


# --------------------------------------------------------------------------- fakes


def _api_error(status: int) -> ApiException:
    return ApiException(status=status, reason=f"HTTP {status}")


class FakePod:
    """Just enough of a V1Pod for reconcile_agent (``metadata`` attrs + ``to_dict()``)."""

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
        exit_code: int | None = None,
        reason: str | None = None,
    ) -> None:
        self.labels = {
            "app.kubernetes.io/managed-by": "voiceplane-operator",
            "voiceplane.io/agent": AGENT,
            "voiceplane.io/revision": revision,
            LABEL_STATE: state.value,
        }
        self.annotations: dict[str, str] = {"voiceplane.io/runner-port": "8080"}
        self.phase, self.ready, self.ip, self.exit_code = phase, ready, ip, exit_code
        self.reason = reason
        self.metadata = SimpleNamespace(
            name=name,
            uid=f"uid-{name}",
            resource_version=rv,
            owner_references=[SimpleNamespace(uid=UID, kind="VoiceAgent")],
        )

    def to_dict(self) -> dict[str, Any]:
        statuses = []
        if self.exit_code is not None:
            statuses = [{"state": {"terminated": {"reason": "Error", "exit_code": self.exit_code}}}]
        return {
            "metadata": {
                "name": self.metadata.name,
                "namespace": NS,
                "labels": dict(self.labels),
                "annotations": dict(self.annotations),
            },
            "status": {
                "phase": self.phase,
                "pod_ip": self.ip,
                "conditions": [{"type": "Ready", "status": "True" if self.ready else "False"}],
                "container_statuses": statuses,
                "reason": self.reason,
            },
        }


class FakeCore:
    """CoreV1Api stand-in: a pod store with JSON-patch ``test`` semantics and preconditions."""

    def __init__(self) -> None:
        self.pods: dict[str, FakePod] = {}
        self.listed: list[FakePod] | None = None  # stale LIST snapshot, if set
        self.events: list[str] = []
        self.kwargs_seen: list[dict[str, Any]] = []
        self.fail_delete: dict[str, int] = {}
        self.fail_create_after: int | None = None
        self.create_calls = 0
        self.create_delay = 0.0
        self.in_flight = 0
        self.max_in_flight = 0
        self.created: list[dict[str, Any]] = []

    def add(self, pod: FakePod) -> FakePod:
        self.pods[pod.metadata.name] = pod
        return pod

    def _seen(self, kwargs: dict[str, Any]) -> None:
        self.kwargs_seen.append(kwargs)

    async def list_namespaced_pod(self, namespace: str, label_selector: str, **kw: Any) -> Any:
        self._seen(kw)
        items = self.listed if self.listed is not None else list(self.pods.values())
        return SimpleNamespace(items=[copy.deepcopy(p) for p in items])

    async def patch_namespaced_pod(self, name: str, namespace: str, body: Any, **kw: Any) -> None:
        self._seen(kw)
        pod = self.pods.get(name)
        if pod is None:
            raise _api_error(404)
        assert isinstance(body, list), "state writes must be JSON patches"
        for op in body:
            key = op["path"].rsplit("/", 1)[-1].replace("~1", "/").replace("~0", "~")
            if op["op"] == "test" and pod.labels.get(key) != op["value"]:
                raise _api_error(422)
        for op in body:
            key = op["path"].rsplit("/", 1)[-1].replace("~1", "/").replace("~0", "~")
            target = pod.labels if "/labels/" in op["path"] else pod.annotations
            if op["op"] in ("replace", "add"):
                target[key] = op["value"]
        self.events.append(f"patch {name} -> {pod.labels[LABEL_STATE]}")

    async def delete_namespaced_pod(
        self, name: str, namespace: str, body: Any = None, **kw: Any
    ) -> None:
        self._seen(kw)
        if name in self.fail_delete:
            raise _api_error(self.fail_delete[name])
        pod = self.pods.get(name)
        if pod is None:
            raise _api_error(404)
        pre = getattr(body, "preconditions", None)
        if pre is not None and pre.uid is not None and pre.uid != pod.metadata.uid:
            raise _api_error(409)
        assert pre is None or pre.resource_version is None, "pod deletes never pin the RV"
        del self.pods[name]
        self.events.append(f"delete {name}")

    async def create_namespaced_pod(self, namespace: str, body: dict[str, Any], **kw: Any) -> None:
        self._seen(kw)
        self.create_calls += 1
        if self.fail_create_after is not None and self.create_calls > self.fail_create_after:
            raise _api_error(403)
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.create_delay)
        finally:
            self.in_flight -= 1
        self.created.append(body)
        self.events.append(f"create {body['metadata']['name']}")


class FakeCustom:
    def __init__(self) -> None:
        self.status_patches: list[dict[str, Any]] = []
        self.fail_status = False

    async def patch_namespaced_custom_object_status(self, **kw: Any) -> None:
        if self.fail_status:
            raise _api_error(500)
        self.status_patches.append(kw["body"]["status"])


class FakeDemand:
    """Stands in for GatewayDemandPoller: (agent, stable, canary) demand per agent."""

    def __init__(self) -> None:
        self.by_agent: dict[tuple[str, str], tuple[int, int, int]] = {}

    def demands(self, namespace: str, agent: str, *_revs: Any) -> tuple[int, int, int]:
        return self.by_agent.get((namespace, agent), (0, 0, 0))

    async def refresh(self) -> None:
        self.refreshes = getattr(self, "refreshes", 0) + 1
        self.by_agent.update(getattr(self, "after_refresh", {}))


class Leader:
    def __init__(self) -> None:
        self.is_leader = True


@pytest.fixture
async def op(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[SimpleNamespace]:
    core, custom, demand = FakeCore(), FakeCustom(), FakeDemand()
    monkeypatch.setattr(main, "_core_v1", core)
    monkeypatch.setattr(main, "_custom_api", custom)
    monkeypatch.setattr(main, "_demand_poller", demand)
    monkeypatch.setattr(main, "_leader_elector", None)
    monkeypatch.setattr(main, "_host_network", None)
    monkeypatch.setattr(main, "_queue", None)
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
    yield SimpleNamespace(core=core, custom=custom, demand=demand)
    for task in main._workers:
        task.cancel()
    if main._periodic_reconcile_task is not None:
        main._periodic_reconcile_task.cancel()
        await asyncio.gather(main._periodic_reconcile_task, return_exceptions=True)
        main._periodic_reconcile_task = None
    await asyncio.gather(*main._workers, return_exceptions=True)


def _spec(**kw: Any) -> dict[str, Any]:
    return {"image": IMAGE, **kw}


def _rev(spec: dict[str, Any]) -> str:
    return compute_revision(VoiceAgentSpec.model_validate(spec))


async def _reconcile(spec: dict[str, Any]) -> dict[str, Any] | None:
    return await main.reconcile_agent(name=AGENT, namespace=NS, spec_dict=spec, uid=UID)


# -------------------------------------------------------------------- scale-down


def _snap(name: str, state: PodState, rev: str, **kw: Any) -> PodSnapshot:
    return PodSnapshot(
        name=name,
        namespace=NS,
        revision=rev,
        state=state,
        phase="Running",
        ready=True,
        pod_ip="10.0.0.1",
        **kw,
    )


@pytest.mark.parametrize("canary", [False, True])
def test_pods_deleted_on_scale_down_are_only_the_excess_warm_pods(canary: bool) -> None:
    raw = _spec(scaling={"minAgents": 1, "maxAgents": 10})
    if canary:
        raw["canary"] = {"revision": "canary0001", "weight": 50, "image": "x:2"}
    spec = VoiceAgentSpec.model_validate(raw)
    rev = compute_revision(spec)
    pods = [_snap(f"s{i}", PodState.WARM, rev) for i in range(4)]
    if canary:
        canary_rev = compute_canary_revision(spec)
        assert canary_rev is not None
        pods += [_snap(f"c{i}", PodState.WARM, canary_rev) for i in range(4)]
    plan = plan_reconciliation(spec, pods, now=1000.0)
    deleted = set(plan.pods_to_delete)
    assert deleted, "the excess warm pods are scaled down"
    assert deleted.isdisjoint({p.name for p in plan.pods_to_mark_warm})
    assert deleted < {p.name for p in pods}
    assert plan.counts.warm + len(deleted) == len(pods)


# ------------------------------------------------------------------ pod revision

# Values compute_revision() produced at HEAD 95df7b4, before the new fields joined it; they
# must not change.
PINNED_DEFAULT = "c2eb09da79"
PINNED_WITH_CODE = "0a4a34b087"


def test_revision_of_default_specs_is_unchanged_by_the_new_fields() -> None:
    assert _rev(_spec()) == PINNED_DEFAULT
    code = _spec(
        codeConfigMap="voiceplane-code-foo",
        codeSha256="ab" * 32,
        env=[{"name": "A", "value": "1"}],
    )
    assert _rev(code) == PINNED_WITH_CODE
    # The same defaults written out explicitly (as the gateway stores them) hash the same.
    explicit = _spec(
        scaling={"reusePolicy": "Never", "minAgents": 2},
        session={"drainGracePeriodSeconds": 3600},
        transports=VoiceAgentSpec.model_validate(_spec()).transports.model_dump(mode="json"),
    )
    assert _rev(explicit) == PINNED_DEFAULT


def test_transports_reuse_policy_and_drain_grace_roll_pods_when_changed() -> None:
    variants = [
        _spec(transports={"sip": {"secretRef": "sip-creds"}}),
        _spec(transports={"livekit": {"secretRef": "lk"}}),
        _spec(transports={"default": "daily"}),
        _spec(transports={"websocket": {"telephonyProviders": ["twilio"]}}),
        _spec(scaling={"reusePolicy": "Cooldown"}),
        _spec(session={"drainGracePeriodSeconds": 600}),
    ]
    revs = [_rev(v) for v in variants]
    assert PINNED_DEFAULT not in revs
    assert len(set(revs)) == len(revs)


# -------------------------------------------------------- canary ConfigMap names


@pytest.mark.parametrize(
    "agent", ["foo", "a1", "x" * 39, "x" * 40, "customer-support-voice-agent-production-us-east-1"]
)
def test_canary_configmap_never_equals_another_agents_stable_configmap(agent: str) -> None:
    canary = canary_code_configmap_name(agent)
    assert len(canary) <= 63
    # The old scheme: foo's canary was the stable ConfigMap of an agent named foo-canary.
    assert legacy_canary_code_configmap_name("foo") == code_configmap_name("foo-canary")
    for other in (agent, f"{agent}-canary", f"{agent}-canary"[:63], "-" + agent):
        assert canary != code_configmap_name(other.strip("-") or "a")
    assert canary_code_configmap_name("foo") != code_configmap_name("foo-canary")
    assert canary.startswith("voiceplane-code--")


def test_pod_builder_accepts_new_and_legacy_canary_configmaps() -> None:
    for cm in (canary_code_configmap_name(AGENT), legacy_canary_code_configmap_name(AGENT)):
        spec = VoiceAgentSpec.model_validate(
            _spec(canary={"revision": "c1", "weight": 10, "image": "x:2", "codeConfigMap": cm})
        )
        manifest = build_agent_pod_manifest(
            agent_name=AGENT,
            namespace=NS,
            revision="c1",
            spec=build_canary_pod_spec(spec),
            owner_uid=UID,
        )
        assert manifest["spec"]["volumes"][0]["configMap"]["name"] == cm


# ------------------------------------------------------ conditional state labels


async def test_ready_pending_pod_is_promoted_by_labelling_it_warm(op: Any) -> None:
    # The label is the pool's only record: once it says WARM, Gateways can claim the pod.
    spec = _spec(scaling={"minAgents": 1})
    op.core.add(FakePod("p1", PodState.PENDING, _rev(spec)))
    await _reconcile(spec)
    assert op.core.pods["p1"].labels[LABEL_STATE] == "warm"
    assert "patch p1 -> warm" in op.core.events


async def test_pod_claimed_before_the_warm_patch_is_left_alone(op: Any) -> None:
    spec = _spec(scaling={"minAgents": 1})
    pod = op.core.add(FakePod("p1", PodState.PENDING, _rev(spec)))
    op.core.listed = [copy.deepcopy(pod)]  # the LIST still says PENDING ...
    pod.labels[LABEL_STATE] = "active"  # ... but a gateway already moved it
    await _reconcile(spec)
    assert pod.labels[LABEL_STATE] == "active"


async def test_draining_patch_is_conditional_on_the_pod_still_being_active(op: Any) -> None:
    spec = _spec(scaling={"minAgents": 0})
    old = op.core.add(FakePod("old", PodState.ACTIVE, "oldrev0001"))
    op.core.listed = [copy.deepcopy(old)]
    old.labels[LABEL_STATE] = "warm"  # Cooldown release after the LIST
    await _reconcile(spec)
    assert old.labels[LABEL_STATE] == "warm"

    old.labels[LABEL_STATE] = "active"
    op.core.listed = None
    await _reconcile(spec)
    assert old.labels[LABEL_STATE] == "draining"
    assert "voiceplane.io/drain-started-at" in old.annotations


# ------------------------------ per-pod errors, scale-down and cold-start demand


async def test_one_pods_api_error_does_not_abort_the_pass(op: Any) -> None:
    spec = _spec(scaling={"minAgents": 2})
    op.core.add(FakePod("dead-1", PodState.WARM, _rev(spec), phase="Succeeded"))
    op.core.add(FakePod("dead-2", PodState.WARM, _rev(spec), phase="Succeeded"))
    op.core.fail_delete["dead-1"] = 403
    status = await _reconcile(spec)
    assert "delete dead-2" in op.core.events
    assert len(op.core.created) == 2  # creates still happen
    assert status is not None and status["counts"]["pending"] == 2


async def test_scale_down_retires_a_warm_pod_before_deleting_it(op: Any) -> None:
    spec = _spec(scaling={"minAgents": 0})
    op.core.add(FakePod("w1", PodState.WARM, _rev(spec)))
    await _reconcile(spec)
    # Flipped WARM -> TERMINATED first (no Gateway can claim it after that), then deleted.
    assert op.core.events.index("patch w1 -> terminated") < op.core.events.index("delete w1")
    assert "w1" not in op.core.pods


async def test_scale_down_leaves_a_pod_claimed_since_the_list(op: Any) -> None:
    spec = _spec(scaling={"minAgents": 0})
    pod = op.core.add(FakePod("w1", PodState.WARM, _rev(spec)))
    op.core.listed = [copy.deepcopy(pod)]  # the LIST still says WARM ...
    pod.labels[LABEL_STATE] = "active"  # ... but a Gateway claimed it since
    await _reconcile(spec)
    assert "w1" in op.core.pods and pod.labels[LABEL_STATE] == "active"
    assert not any(e.startswith("delete w1") for e in op.core.events)


async def test_kubelet_status_writes_never_block_a_delete(op: Any) -> None:
    # Pods' resourceVersions move on every kubelet status write; deletes must not pin them.
    spec = _spec(scaling={"minAgents": 0})
    pod = op.core.add(FakePod("w1", PodState.WARM, _rev(spec), rv="5"))
    op.core.listed = [copy.deepcopy(pod)]
    pod.metadata.resource_version = "6"
    await _reconcile(spec)
    assert "w1" not in op.core.pods


async def test_cold_start_demand_from_the_gateways_creates_pods(op: Any) -> None:
    spec = _spec(scaling={"minAgents": 0, "maxAgents": 5})
    op.demand.by_agent[(NS, AGENT)] = (2, 2, 0)
    await _reconcile(spec)
    assert len(op.core.created) == 2


async def test_a_served_waiter_in_a_stale_snapshot_starts_no_extra_pod(op: Any) -> None:
    # The claim that served the only waiter triggers this pass; the last poll still shows it.
    spec = _spec(scaling={"minAgents": 0, "maxAgents": 5})
    pod = op.core.add(FakePod("cold-1", PodState.ACTIVE, _rev(spec)))
    pod.labels["voiceplane.io/session-id"] = "s1"
    op.demand.by_agent[(NS, AGENT)] = (1, 1, 0)
    op.demand.after_refresh = {(NS, AGENT): (0, 0, 0)}
    await _reconcile(spec)
    assert op.demand.refreshes == 1
    assert op.core.created == []


# ------------------------------------------------ bounded concurrent pod creates


async def test_pod_creates_run_concurrently_bounded_and_capped_per_pass(
    op: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(main.operator_config, "pod_create_concurrency", 3)
    monkeypatch.setattr(main.operator_config, "max_pod_creates_per_pass", 7)
    op.core.create_delay = 0.01
    spec = _spec(scaling={"minAgents": 10, "maxAgents": 20})
    await _reconcile(spec)
    assert len(op.core.created) == 7
    assert op.core.max_in_flight == 3
    assert (NS, AGENT) in main._dirty, "the rest is left to an immediate follow-up pass"


async def test_create_failure_stops_further_creates_and_reports_degraded(
    op: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    op.core.fail_create_after = 1
    op.core.create_delay = 0.01
    monkeypatch.setattr(main.operator_config, "pod_create_concurrency", 1)
    status = await _reconcile(_spec(scaling={"minAgents": 4}))
    assert len(op.core.created) == 1
    assert op.core.create_calls == 2, "no further creates are started after a failure"
    assert status is not None and status["phase"] == "Degraded"
    assert "Failed to create pod" in status["message"]
    assert status["counts"]["pending"] == 1


# --------------------------------------------------- crash backoff and lost pods


async def test_crashing_bot_backs_off_creation_and_reports_the_exit_reason(op: Any) -> None:
    spec = _spec(scaling={"minAgents": 1})
    rev = _rev(spec)
    op.core.add(FakePod("c1", PodState.PENDING, rev, phase="Failed", ready=False, exit_code=3))
    status = await _reconcile(spec)
    assert status is not None and status["phase"] == "Degraded"
    assert "exit code 3" in status["message"]
    assert status["conditions"][0]["type"] == "Degraded"
    assert op.core.created == [], "no replacement while backing off"
    # Still inside the backoff window on the next pass.
    status = await _reconcile(spec)
    assert op.core.created == [] and status is not None and status["phase"] == "Degraded"
    # Window over: one new attempt; a pod that becomes ready resets the backoff.
    main._crash_backoff[(NS, AGENT)][rev].until_monotonic = 0.0
    await _reconcile(spec)
    assert len(op.core.created) == 1
    created = op.core.created[0]["metadata"]["name"]
    op.core.add(FakePod(created, PodState.PENDING, rev))
    await _reconcile(spec)
    assert (NS, AGENT) not in main._crash_backoff


@pytest.mark.parametrize(
    "pod",
    [
        FakePod("ev", PodState.WARM, PINNED_DEFAULT, phase="Failed", reason="Evicted"),
        FakePod("oom", PodState.WARM, PINNED_DEFAULT, phase="Failed", exit_code=137),
        FakePod("node", PodState.PENDING, PINNED_DEFAULT, phase="Failed", reason="Shutdown"),
    ],
)
async def test_pods_lost_to_the_node_or_after_warm_up_are_replaced_at_once(
    op: Any, pod: FakePod
) -> None:
    op.core.add(pod)
    status = await _reconcile(_spec(scaling={"minAgents": 1}))
    assert len(op.core.created) == 1
    assert (NS, AGENT) not in main._crash_backoff
    assert status is not None and status["conditions"] == []


# ----------------------------------- invalid specs, status cache and leadership


async def test_invalid_spec_is_rejected_not_retried(op: Any) -> None:
    status = await _reconcile({"image": IMAGE, "scaling": {"minAgents": 5, "maxAgents": 2}})
    assert status is not None and status["phase"] == "Rejected"
    assert "Invalid VoiceAgent spec" in status["message"]


async def test_failed_status_patch_does_not_poison_the_status_cache(op: Any) -> None:
    op.custom.fail_status = True
    await main._reconcile_and_patch(AGENT, NS, _spec(), UID)
    assert (NS, AGENT) not in main._last_patched_status
    op.custom.fail_status = False
    await main._reconcile_and_patch(AGENT, NS, _spec(), UID)
    assert (NS, AGENT) in main._last_patched_status


async def test_lost_leadership_mid_pass_stops_mutations(
    op: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    leader = Leader()
    monkeypatch.setattr(main, "_leader_elector", leader)
    spec = _spec(scaling={"minAgents": 2})
    op.core.add(FakePod("dead", PodState.WARM, _rev(spec), phase="Failed"))
    original = op.core.list_namespaced_pod

    async def list_then_lose(*a: Any, **kw: Any) -> Any:
        res = await original(*a, **kw)
        leader.is_leader = False
        return res

    op.core.list_namespaced_pod = list_then_lose
    await main._reconcile_and_patch(AGENT, NS, spec, UID)
    assert op.core.events == [] and op.core.created == []
    assert op.custom.status_patches == []


def test_leader_change_clears_the_status_cache_and_requeues_every_agent(op: Any) -> None:
    main._agents[(NS, AGENT)] = main._AgentRef(spec=_spec(), uid=UID, generation=1)
    main._last_patched_status[(NS, AGENT)] = {"phase": "Ready"}
    main._on_leadership_change(True)
    assert main._last_patched_status == {}
    assert (NS, AGENT) in main._dirty


# ------------------------------------------------------------- API call timeouts


async def test_every_kubernetes_call_in_a_pass_carries_a_timeout(op: Any) -> None:
    spec = _spec(scaling={"minAgents": 1})
    op.core.add(FakePod("p1", PodState.PENDING, _rev(spec)))
    op.core.add(FakePod("gone", PodState.WARM, _rev(spec), phase="Succeeded"))
    await _reconcile(spec)
    assert op.core.kwargs_seen
    assert all(kw.get("_request_timeout") for kw in op.core.kwargs_seen)


async def test_reconcile_pass_is_time_bounded(op: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(main.operator_config, "reconcile_timeout_seconds", 0.05)

    async def hang(*_a: Any, **_kw: Any) -> Any:
        await asyncio.sleep(10)

    op.core.list_namespaced_pod = hang
    main._agents[(NS, AGENT)] = main._AgentRef(spec=_spec(), uid=UID, generation=1)
    main._dirty.add((NS, AGENT))
    with pytest.raises(TimeoutError):
        await main._run_reconcile(NS, AGENT)
    assert not main._agent_lock(NS, AGENT).locked()


# -------------------------------------------------------------------------- scheduler


async def test_events_during_a_pass_collapse_into_exactly_one_follow_up(
    op: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow(name: str, namespace: str, spec: Any, uid: Any) -> None:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()

    monkeypatch.setattr(main, "_reconcile_and_patch_locked", slow)
    monkeypatch.setattr(main.operator_config, "reconcile_workers", 4)
    main._agents[(NS, AGENT)] = main._AgentRef(spec=_spec(), uid=UID, generation=1)
    main._start_workers()
    main._request_reconcile(NS, AGENT)
    await asyncio.wait_for(started.wait(), 1)
    for _ in range(50):  # pod events, demand wake-ups, timer ... while the pass runs
        main._request_reconcile(NS, AGENT)
        await asyncio.sleep(0)
    release.set()
    for _ in range(50):
        await asyncio.sleep(0.005)
    assert calls == 2


async def test_demand_change_only_marks_the_agent_dirty(
    op: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from voiceplane_operator.demand_poller import GatewayDemandPoller

    async def must_not_run(*_a: Any, **_kw: Any) -> None:
        raise AssertionError("the poller must not reconcile inline")

    monkeypatch.setattr(main, "_run_reconcile", must_not_run)
    poller = GatewayDemandPoller(
        op.core,
        namespace="voiceplane-system",
        label_selector="app.kubernetes.io/component=gateway",
        port=8000,
        internal_auth_secret="x" * 32,
        on_change=main._request_reconcile,
    )
    poller._by_gateway["gw-1"] = (asyncio.get_running_loop().time(), {(NS, AGENT, "r1"): 1})
    op.core.listed = []  # no gateway pods to poll this time; the cached answer still counts

    async def no_poll(*_a: Any, **_kw: Any) -> dict[Any, int]:
        return {}

    monkeypatch.setattr(poller, "_poll_gateway", no_poll)
    await poller.poll_once(session=None)  # type: ignore[arg-type]
    assert (NS, AGENT) in main._dirty
    assert poller.demands(NS, AGENT, "r1", None) == (1, 1, 0)


def _cr_event(kind: str | None, generation: int, **meta: Any) -> dict[str, Any]:
    return {
        "type": kind,
        "object": {
            "metadata": {
                "name": AGENT,
                "namespace": NS,
                "uid": UID,
                "generation": generation,
                **meta,
            },
            "spec": _spec(),
            "status": {"currentRevision": "r1"},
        },
    }


async def test_voiceagent_watch_feeds_the_cache_and_only_spec_changes_queue_work(
    op: Any,
) -> None:
    await main.on_agent_event(event=_cr_event(None, 1))  # initial listing (resume)
    assert (NS, AGENT) in main._dirty and main._agents[(NS, AGENT)].uid == UID
    main._dirty.clear()
    await main.on_agent_event(event=_cr_event("MODIFIED", 1))  # our own status patch
    assert (NS, AGENT) not in main._dirty
    await main.on_agent_event(event=_cr_event("MODIFIED", 2))  # spec change
    assert (NS, AGENT) in main._dirty
    main._dirty.clear()
    await main.on_agent_event(event=_cr_event("DELETED", 2))
    assert (NS, AGENT) not in main._agents and (NS, AGENT) in main._deleted_agents
    # Late pod events of the deleted agent cost no GET.
    assert await main._agent_ref(NS, AGENT) is None


async def test_late_deleted_event_of_a_previous_object_keeps_the_recreated_agent(
    op: Any,
) -> None:
    await main.on_agent_event(event=_cr_event(None, 1))  # the re-created agent (uid UID)
    old = _cr_event("DELETED", 7)
    old["object"]["metadata"]["uid"] = "previous-uid"
    await main.on_agent_event(event=old)
    assert main._agents[(NS, AGENT)].uid == UID
    assert (NS, AGENT) not in main._deleted_agents


async def test_standby_caches_but_never_queues(op: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    leader = Leader()
    leader.is_leader = False
    monkeypatch.setattr(main, "_leader_elector", leader)
    await main.on_agent_event(event=_cr_event(None, 1))
    await main.on_pod_event(meta={"labels": {"voiceplane.io/agent": AGENT}}, namespace=NS)
    assert (NS, AGENT) in main._agents and not main._dirty


def test_timer_start_is_jittered_over_the_interval() -> None:
    delays = {main._timer_initial_delay() for _ in range(20)}
    assert len(delays) > 1
    assert all(0 <= d <= main.operator_config.reconcile_interval_seconds for d in delays)
    assert main.operator_config.reconcile_interval_seconds >= 60


async def test_failed_reconcile_is_retried_by_the_worker(
    op: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts = 0

    async def flaky(*_a: Any, **_kw: Any) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise _api_error(500)

    monkeypatch.setattr(main, "_reconcile_and_patch_locked", flaky)
    monkeypatch.setattr(main, "_RETRY_BASE_SECONDS", 0.02)
    main._agents[(NS, AGENT)] = main._AgentRef(spec=_spec(), uid=UID, generation=1)
    main._start_workers()
    main._request_reconcile(NS, AGENT)
    for _ in range(100):
        if attempts >= 2:
            break
        await asyncio.sleep(0.01)
    assert attempts == 2


# ----------------------------------------------------------- startup pod listing


async def test_startup_filters_pods_server_side_and_chunks_the_initial_list(
    op: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nothing() -> None:
        return None

    monkeypatch.setattr(main, "start_http_server", lambda _port: None)
    monkeypatch.setattr(main, "_init_clients", nothing)
    monkeypatch.setattr(main, "_core_v1", SimpleNamespace())
    monkeypatch.setattr(main.GatewayDemandPoller, "run", lambda _self: nothing())
    monkeypatch.setattr(main.operator_config, "leader_election", False)
    monkeypatch.setattr(main.operator_config, "host_network_policies", None)
    settings = kopf.OperatorSettings()
    await main.on_startup(settings=settings)
    await asyncio.sleep(0)
    from kopf._cogs.structs import references

    pods = references.Resource(group="", version="v1", plural="pods", kind="Pod", namespaced=True)
    secrets = references.Resource(
        group="", version="v1", plural="secrets", kind="Secret", namespaced=True
    )
    assert settings.watching.label_selectors.collect(pods) == [
        "app.kubernetes.io/managed-by=voiceplane-operator"
    ]
    assert settings.watching.label_selectors.collect(secrets) == []
    assert settings.watching.chunk_size == main.operator_config.watch_list_chunk_size
    assert settings.peering.standalone is True
    assert main._workers, "the reconcile worker pool is running"


# ------------------------------------------------------------------ leader lease


async def test_skewed_renew_time_never_takes_over_a_live_lease() -> None:
    from datetime import UTC, datetime, timedelta

    from voiceplane_operator.leader import LeaseLeaderElector

    lease = SimpleNamespace(
        spec=SimpleNamespace(
            holder_identity="op-1",
            renew_time=datetime.now(UTC) - timedelta(seconds=120),  # holder's clock is behind
            lease_duration_seconds=15,
            acquire_time=None,
        )
    )

    class Api:
        replaced = 0

        async def read_namespaced_lease(self, **_kw: Any) -> Any:
            return lease

        async def replace_namespaced_lease(self, **_kw: Any) -> Any:
            Api.replaced += 1
            return lease

    changes: list[bool] = []
    standby = LeaseLeaderElector(identity="op-2", on_change=changes.append)
    standby._coord_api = Api()  # type: ignore[assignment]
    assert await standby.try_acquire_or_renew() is False
    assert Api.replaced == 0
    standby._observed_at_monotonic -= 16  # same lease unchanged for a full duration
    assert await standby.try_acquire_or_renew() is True
    standby._notify()
    assert changes == [True]


# --------------------------------------------------------- host-network policy sync


class FakeNet:
    def __init__(self) -> None:
        self.policies: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[str] = []
        self.read_delay = 0.0
        self.write_delay = 0.0
        self.in_flight = 0
        self.max_in_flight = 0
        self.nodes = [f"10.1.{i // 250}.{i % 250 + 1}" for i in range(7)]
        self.namespaces = [f"tenant-{i}" for i in range(12)]
        self.api_client = SimpleNamespace(sanitize_for_serialization=lambda o: o)
        self.on_write: Any = None

    def _page(self, items: list[Any], kw: dict[str, Any], as_dict: bool) -> Any:
        start = int(kw.get("_continue") or 0)
        limit = 3
        chunk, nxt = items[start : start + limit], start + limit
        token = str(nxt) if nxt < len(items) else None
        if as_dict:
            return {"items": chunk, "metadata": {"continue": token}}
        return SimpleNamespace(items=chunk, metadata=SimpleNamespace(_continue=token))

    async def list_node(self, **kw: Any) -> Any:
        assert kw["_request_timeout"] and kw["limit"]
        nodes = [
            {
                "metadata": {"name": ip},
                "status": {"addresses": [{"type": "InternalIP", "address": ip}]},
            }
            for ip in self.nodes
        ]
        return self._page(nodes, kw, as_dict=True)

    async def list_cluster_custom_object(self, **_kw: Any) -> Any:
        raise _api_error(404)

    async def list_namespace(self, label_selector: str, **kw: Any) -> Any:
        items = [
            SimpleNamespace(metadata=SimpleNamespace(name=n), status=None) for n in self.namespaces
        ]
        return self._page(items, kw, as_dict=False)

    def _obj(self, body: dict[str, Any]) -> Any:
        md = body["metadata"]
        return SimpleNamespace(
            metadata=SimpleNamespace(
                name=md["name"],
                namespace=md["namespace"],
                labels=md.get("labels"),
                annotations=md.get("annotations"),
                resource_version=md.get("resourceVersion"),
                owner_references=None,
            )
        )

    async def list_network_policy_for_all_namespaces(self, label_selector: str, **kw: Any) -> Any:
        return self._page([self._obj(b) for b in self.policies.values()], kw, as_dict=False)

    async def read_namespaced_network_policy(self, name: str, namespace: str, **kw: Any) -> Any:
        assert kw["_request_timeout"]
        self.calls.append(f"read {namespace}")
        await asyncio.sleep(self.read_delay)
        if (namespace, name) not in self.policies:
            raise _api_error(404)
        return self._obj(self.policies[(namespace, name)])

    async def _write(self, label: str, key: tuple[str, str], body: dict[str, Any]) -> None:
        if self.on_write is not None:
            self.on_write()
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            await asyncio.sleep(self.write_delay)
        finally:
            self.in_flight -= 1
        self.calls.append(f"{label} {key[0]}")
        stored = copy.deepcopy(body)
        stored["metadata"]["resourceVersion"] = str(len(self.calls))
        self.policies[key] = stored

    async def create_namespaced_network_policy(self, namespace: str, body: Any, **kw: Any) -> None:
        await self._write("create", (namespace, body["metadata"]["name"]), body)

    async def replace_namespaced_network_policy(
        self, name: str, namespace: str, body: Any, **kw: Any
    ) -> None:
        await self._write("replace", (namespace, name), body)

    async def delete_namespaced_network_policy(self, name: str, namespace: str, **kw: Any) -> None:
        self.calls.append(f"delete {namespace}")
        self.policies.pop((namespace, name), None)


TENANT_ONLY = {
    "tenant": {"podSelector": {"matchLabels": {"a": "b"}}, "egress": [{"ports": [{"port": 7880}]}]}
}


def _hn(net: FakeNet, leader: Any = lambda: True, **kw: Any) -> HostNetworkPolicySync:
    sync = HostNetworkPolicySync(
        skeletons=copy.deepcopy(TENANT_ONLY),
        release_namespace="voiceplane-system",
        operator_deployment=None,
        is_leader=leader,
        **kw,
    )
    sync._core = sync._net = sync._custom = sync._apps = net  # type: ignore[assignment]
    return sync


async def test_sync_paginates_and_writes_only_changed_policies_in_bounded_parallel() -> None:
    net = FakeNet()
    net.write_delay = 0.01
    sync = _hn(net, max_parallel=4)
    assert await sync.sync_once()
    assert len(sync.cidrs or ()) == 7, "every node page was read"
    assert len(net.policies) == 12, "every namespace page was read"
    assert net.max_in_flight == 4
    net.calls.clear()
    assert await sync.sync_once()
    assert not [c for c in net.calls if c.startswith(("create", "replace"))]
    net.nodes.append("10.9.9.9")  # node joins: every tenant policy content changes once
    assert await sync.sync_once()
    assert len([c for c in net.calls if c.startswith("replace")]) == 12


async def test_ensure_tenant_namespace_does_not_wait_for_a_full_resync() -> None:
    net = FakeNet()
    sync = _hn(net)
    async with sync._lock:  # a long resync pass holds the global lock
        await asyncio.wait_for(sync.ensure_tenant_namespace("tenant-new"), 1)
    assert ("tenant-new", hn.HOST_NETWORK_TENANT_POLICY) in net.policies
    net.calls.clear()
    await sync.ensure_tenant_namespace("tenant-new")  # already current: no API call at all
    assert net.calls == []


async def test_forgotten_namespace_gets_its_policy_again_when_recreated() -> None:
    net = FakeNet()
    sync = _hn(net)
    await sync.ensure_tenant_namespace("tenant-0")
    assert "tenant-0" in sync._tenant_applied
    net.namespaces.remove("tenant-0")
    await sync.sync_once()  # namespace gone: its policy and cache entry are dropped
    assert "tenant-0" not in sync._tenant_applied
    net.policies.pop(("tenant-0", hn.HOST_NETWORK_TENANT_POLICY), None)
    await sync.ensure_tenant_namespace("tenant-0")  # re-created under the same name
    assert ("tenant-0", hn.HOST_NETWORK_TENANT_POLICY) in net.policies


async def test_ensure_tenant_namespace_is_time_bounded() -> None:
    net = FakeNet()
    sync = _hn(net)
    sync.cidrs = {"10.0.0.1/32"}
    net.read_delay = 5
    with pytest.raises(TimeoutError):
        await sync.ensure_tenant_namespace("tenant-slow", timeout=0.05)


async def test_sync_stops_writing_once_leadership_is_lost() -> None:
    net = FakeNet()
    state = {"leader": True}
    sync = _hn(net, leader=lambda: state["leader"], max_parallel=1)

    def lose() -> None:
        state["leader"] = False

    net.on_write = lose
    assert not await sync.sync_once()
    assert len([c for c in net.calls if c.startswith("create")]) == 1
