"""Unit tests for the Operator Pod-Pool FSM reconciler, Pod manifest builder, and the operator's
check that a tenant isolation NetworkPolicy has not been widened."""

from __future__ import annotations

from typing import Any

from helm_render import GUARD_OFF, render, requires_helm
from voiceplane_common.constants import PodState, canary_code_configmap_name
from voiceplane_common.crd import (
    CanarySpec,
    ObservabilitySpec,
    ScalingSpec,
    SessionSpec,
    VoiceAgentSpec,
    build_canary_pod_spec,
    compute_canary_revision,
    compute_revision,
)
from voiceplane_operator.pod_builder import PodSpecRejected, build_agent_pod_manifest
from voiceplane_operator.reconciler import PodSnapshot, plan_reconciliation


def _make_spec(**kwargs) -> VoiceAgentSpec:
    defaults = {
        "image": "repo/voice-bot:v1",
        "scaling": ScalingSpec(minAgents=2, maxAgents=5, cooldownSeconds=300),
        "session": SessionSpec(maxDurationSeconds=600, drainGracePeriodSeconds=600),
    }
    defaults.update(kwargs)
    return VoiceAgentSpec(**defaults)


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
            namespace="voiceplane-agents",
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
            namespace="voiceplane-agents",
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
            namespace="voiceplane-agents",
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
            namespace="voiceplane-agents",
            revision=old_rev,
            state=PodState.WARM,
            phase="Running",
            ready=True,
            pod_ip="10.0.0.10",
        ),
        PodSnapshot(
            name="old-active",
            namespace="voiceplane-agents",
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
            namespace="voiceplane-agents",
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
        namespace="voiceplane-agents",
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


def test_pod_builder_injects_secrets_otel_and_owner_reference() -> None:
    spec = _make_spec(
        secretRefs=["ai-keys"],
        observability=ObservabilitySpec(enableOtel=True, otlpEndpoint="http://otel:4317"),
    )
    manifest = build_agent_pod_manifest(
        agent_name="voice-agent",
        namespace="voiceplane-agents",
        revision=compute_revision(spec),
        spec=spec,
        owner_uid="uid-123",
    )
    container = manifest["spec"]["containers"][0]
    assert container["envFrom"] == [{"secretRef": {"name": "ai-keys", "optional": False}}]
    env_map = {e["name"]: e.get("value") for e in container["env"]}
    assert env_map["OTEL_EXPORTER_OTLP_ENDPOINT"] == "http://otel:4317"
    assert manifest["metadata"]["ownerReferences"][0]["uid"] == "uid-123"


def test_canary_reconciler_warms_both_tracks_and_preserves_active_canary_pods() -> None:
    spec = _make_spec(
        image="repo/voice-bot:v1",
        scaling=ScalingSpec(minAgents=4, maxAgents=10),
        canary=CanarySpec(
            revision="canary0001",
            weight=25,
            image="repo/voice-bot:v2-canary",
            codeConfigMap=canary_code_configmap_name("voice-agent"),
        ),
    )
    stable_rev = compute_revision(spec)
    canary_rev = compute_canary_revision(spec)
    assert canary_rev is not None

    # Initial warm-up splits 4 minAgents -> 3 stable + 1 canary
    init_plan = plan_reconciliation(spec=spec, pods=[], now=1000.0)
    assert init_plan.canary_revision == canary_rev
    assert init_plan.pods_to_create == 3
    assert init_plan.canary_pods_to_create == 1

    # Active canary pod is NOT drained while canary is enabled; stale v0 pod IS drained
    pods = [
        PodSnapshot(
            name="canary-active",
            namespace="voiceplane-agents",
            revision=canary_rev,
            state=PodState.ACTIVE,
            phase="Running",
            ready=True,
            pod_ip="10.0.0.40",
            session_started_at=995.0,
        ),
        PodSnapshot(
            name="canary-warm",
            namespace="voiceplane-agents",
            revision=canary_rev,
            state=PodState.WARM,
            phase="Running",
            ready=True,
            pod_ip="10.0.0.41",
        ),
        PodSnapshot(
            name="stable-warm",
            namespace="voiceplane-agents",
            revision=stable_rev,
            state=PodState.WARM,
            phase="Running",
            ready=True,
            pod_ip="10.0.0.42",
        ),
    ]
    steady = plan_reconciliation(spec=spec, pods=pods, now=1000.0)
    assert "canary-active" not in steady.pods_to_mark_draining
    assert "canary-warm" not in steady.pods_to_delete
    assert steady.pods_to_create == 2
    assert steady.canary_pods_to_create == 0

    # Building canary pod manifest accepts the managed canary ConfigMap and rejects arbitrary ones
    canary_pod_spec = build_canary_pod_spec(spec)
    manifest = build_agent_pod_manifest(
        agent_name="voice-agent",
        namespace="voiceplane-agents",
        revision=canary_rev,
        spec=canary_pod_spec,
        owner_uid="uid-456",
    )
    assert manifest["spec"]["containers"][0]["image"] == "repo/voice-bot:v2-canary"
    assert (
        manifest["spec"]["volumes"][0]["configMap"]["name"] == "voiceplane-code--voice-agent-canary"
    )

    bad_spec = canary_pod_spec.model_copy(update={"codeConfigMap": "kube-root-ca.crt"})
    try:
        build_agent_pod_manifest(
            agent_name="voice-agent",
            namespace="voiceplane-agents",
            revision=canary_rev,
            spec=bad_spec,
        )
        raise AssertionError("Expected PodSpecRejected for unmanaged ConfigMap")
    except PodSpecRejected:
        pass


# Post-remediation review 2026-11-24, finding E4.
def test_operator_detects_rewritten_isolation_policy() -> None:
    from voiceplane_operator.main import policy_spec_enforces

    expected = {
        "podSelector": {"matchLabels": {"app.kubernetes.io/managed-by": "voiceplane-operator"}},
        "policyTypes": ["Ingress", "Egress"],
        "egress": [{"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": ["10.0.0.0/8"]}}]}],
    }
    # API-server defaults (protocol) are tolerated.
    live = {
        **expected,
        "egress": [
            {
                "to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": ["10.0.0.0/8"]}}],
                "ports": None,
            }
        ],
    }
    assert policy_spec_enforces(expected, live)
    # Widened: except-list removed, extra ingress allowed, selector changed, extra egress rule.
    assert not policy_spec_enforces(
        expected, {**expected, "egress": [{"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}]}]}
    )
    assert not policy_spec_enforces(expected, {**expected, "ingress": [{}]})
    assert not policy_spec_enforces(expected, {**expected, "podSelector": {"matchLabels": {}}})
    assert not policy_spec_enforces(expected, {**expected, "egress": [*expected["egress"], {}]})


# Post-remediation review 2026-11-24, finding E4.
@requires_helm
async def test_rendered_isolation_policy_survives_api_round_trip() -> None:
    """The chart's real isolation spec, as the API server hands it back, passes the check."""
    import json as _json

    from kubernetes_asyncio.client import ApiClient
    from voiceplane_operator.main import policy_spec_enforces

    docs = render(base=GUARD_OFF, show_only=["templates/operator.yaml"])
    env = next(
        e
        for d in docs
        if d.get("kind") == "Deployment"
        for c in d["spec"]["template"]["spec"]["containers"]
        for e in c.get("env", [])
        if e["name"] == "VOICEPLANE_AGENT_NETWORK_POLICY_SPEC_JSON"
    )
    expected = _json.loads(env["value"])

    api = ApiClient()
    model = api._ApiClient__deserialize(expected, "V1NetworkPolicySpec")
    round_tripped = api.sanitize_for_serialization(model)

    def drop_empty(v: Any) -> Any:  # the API server omits empty lists and maps
        if isinstance(v, dict):
            return {k: drop_empty(x) for k, x in v.items() if x not in ([], {}, None)}
        if isinstance(v, list):
            return [drop_empty(x) for x in v]
        return v

    assert policy_spec_enforces(expected, round_tripped)
    assert policy_spec_enforces(expected, drop_empty(round_tripped))
    await api.close()
