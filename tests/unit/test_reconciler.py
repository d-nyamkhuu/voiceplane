"""Unit tests for the Operator Pod-Pool FSM reconciler and Pod manifest builder."""

from __future__ import annotations

from pipecat_k8s_common.constants import PodState
from pipecat_k8s_common.crd import (
    ObservabilitySpec,
    PipecatAgentSpec,
    ScalingSpec,
    SessionSpec,
    compute_revision,
)
from pipecat_k8s_operator.pod_builder import build_agent_pod_manifest
from pipecat_k8s_operator.reconciler import PodSnapshot, plan_reconciliation


def _make_spec(**kwargs) -> PipecatAgentSpec:
    defaults = {
        "image": "repo/voice-bot:v1",
        "scaling": ScalingSpec(minAgents=2, maxAgents=5, cooldownSeconds=300),
        "session": SessionSpec(maxDurationSeconds=600, drainGracePeriodSeconds=600),
    }
    defaults.update(kwargs)
    return PipecatAgentSpec(**defaults)


def test_initial_prewarm_creates_min_agents() -> None:
    spec = _make_spec()
    plan = plan_reconciliation(spec=spec, pods=[], now=1000.0)
    assert plan.pods_to_create == 2
    assert plan.phase == "Scaling"


def test_pending_ready_pod_promoted_to_warm() -> None:
    spec = _make_spec(scaling=ScalingSpec(minAgents=1, maxAgents=3))
    rev = compute_revision(spec)
    pods = [
        PodSnapshot(
            name="bot-1",
            namespace="pipecat-agents",
            revision=rev,
            state=PodState.PENDING,
            phase="Running",
            ready=True,
            pod_ip="10.0.0.5",
        )
    ]
    plan = plan_reconciliation(spec=spec, pods=pods, now=1000.0)
    assert len(plan.pods_to_mark_warm) == 1
    assert plan.pods_to_mark_warm[0].name == "bot-1"
    assert plan.pods_to_create == 0
    assert plan.counts.warm == 1


def test_active_claim_triggers_warm_buffer_replenishment_bounded_by_max() -> None:
    spec = _make_spec(scaling=ScalingSpec(minAgents=2, maxAgents=3))
    rev = compute_revision(spec)
    pods = [
        PodSnapshot(
            name="bot-active",
            namespace="pipecat-agents",
            revision=rev,
            state=PodState.ACTIVE,
            phase="Running",
            ready=True,
            pod_ip="10.0.0.1",
            session_id="s1",
            session_started_at=990.0,
        ),
        PodSnapshot(
            name="bot-warm",
            namespace="pipecat-agents",
            revision=rev,
            state=PodState.WARM,
            phase="Running",
            ready=True,
            pod_ip="10.0.0.2",
        ),
    ]
    plan = plan_reconciliation(spec=spec, pods=pods, now=1000.0)
    # 1 active + 1 warm, minAgents=2, maxAgents=3 -> headroom is 2 -> create 1 more warm pod
    assert plan.pods_to_create == 1
    assert plan.counts.active == 1
    assert plan.counts.warm == 1


def test_scale_to_zero_and_cold_start_demand() -> None:
    spec = _make_spec(scaling=ScalingSpec(minAgents=0, maxAgents=5))
    idle_plan = plan_reconciliation(spec=spec, pods=[], now=1000.0, demand=0)
    assert idle_plan.pods_to_create == 0
    assert idle_plan.phase == "Ready"

    demand_plan = plan_reconciliation(spec=spec, pods=[], now=1000.0, demand=2)
    assert demand_plan.pods_to_create == 2


def test_zero_downtime_rolling_update_drains_active_and_recycles_warm() -> None:
    spec_v2 = _make_spec(image="repo/voice-bot:v2", scaling=ScalingSpec(minAgents=1, maxAgents=5))
    old_rev = "oldrev1234"
    pods = [
        PodSnapshot(
            name="old-warm",
            namespace="pipecat-agents",
            revision=old_rev,
            state=PodState.WARM,
            phase="Running",
            ready=True,
            pod_ip="10.0.0.10",
        ),
        PodSnapshot(
            name="old-active",
            namespace="pipecat-agents",
            revision=old_rev,
            state=PodState.ACTIVE,
            phase="Running",
            ready=True,
            pod_ip="10.0.0.11",
            session_id="call-99",
            session_started_at=950.0,
        ),
    ]
    plan = plan_reconciliation(spec=spec_v2, pods=pods, now=1000.0)
    assert "old-warm" in plan.pods_to_delete
    assert "old-active" not in plan.pods_to_delete
    assert "old-active" in plan.pods_to_mark_draining
    assert plan.pods_to_create == 1  # bring up v2 warm pod immediately
    assert plan.counts.draining == 1


def test_watchdog_terminates_runaway_session() -> None:
    spec = _make_spec(session=SessionSpec(maxDurationSeconds=600, drainGracePeriodSeconds=600))
    rev = compute_revision(spec)
    pods = [
        PodSnapshot(
            name="runaway-pod",
            namespace="pipecat-agents",
            revision=rev,
            state=PodState.ACTIVE,
            phase="Running",
            ready=True,
            pod_ip="10.0.0.20",
            session_started_at=100.0,
        )
    ]
    plan = plan_reconciliation(spec=spec, pods=pods, now=1000.0)
    assert "runaway-pod" in plan.pods_to_delete


def test_cooldown_protects_excess_warm_pod_until_expiry() -> None:
    spec = _make_spec(scaling=ScalingSpec(minAgents=0, maxAgents=5, cooldownSeconds=300))
    rev = compute_revision(spec)
    pod = PodSnapshot(
        name="cooldown-pod",
        namespace="pipecat-agents",
        revision=rev,
        state=PodState.WARM,
        phase="Running",
        ready=True,
        pod_ip="10.0.0.30",
        cooldown_until=1200.0,
    )
    during = plan_reconciliation(spec=spec, pods=[pod], now=1100.0)
    assert "cooldown-pod" not in during.pods_to_delete

    after = plan_reconciliation(spec=spec, pods=[pod], now=1201.0)
    assert "cooldown-pod" in after.pods_to_delete


def test_pod_builder_injects_secrets_otel_and_non_privileged_security() -> None:
    spec = _make_spec(
        secretRefs=["ai-keys"],
        observability=ObservabilitySpec(enableOtel=True, otlpEndpoint="http://otel:4317"),
    )
    manifest = build_agent_pod_manifest(
        agent_name="voice-agent",
        namespace="pipecat-agents",
        revision=compute_revision(spec),
        spec=spec,
        owner_uid="uid-123",
    )
    container = manifest["spec"]["containers"][0]
    assert container["envFrom"] == [{"secretRef": {"name": "ai-keys", "optional": False}}]
    env_map = {e["name"]: e.get("value") for e in container["env"]}
    assert env_map["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://otel:4317"
    assert container["securityContext"]["allowPrivilegeEscalation"] is False
    assert manifest["metadata"]["ownerReferences"][0]["uid"] == "uid-123"
