"""Unit tests for code ConfigMap names, canary cold-start, and Helm media modes."""

from __future__ import annotations

from helm_render import API_CIDR, container, find, render, render_error, strong_secret
from voiceplane_common.constants import canary_code_configmap_name, code_configmap_name
from voiceplane_common.crd import CanarySpec, ScalingSpec, VoiceAgentSpec
from voiceplane_operator.reconciler import plan_reconciliation


def test_long_agent_code_configmap_names_never_collide() -> None:
    prefix = "customer-support-voice-agent-production-us-east-"
    agent_a = prefix + "alpha"
    agent_b = prefix + "bravo"
    assert len(agent_a) <= 63 and len(agent_b) <= 63

    cm_a = code_configmap_name(agent_a)
    cm_b = code_configmap_name(agent_b)
    assert cm_a != cm_b
    assert len(cm_a) <= 63 and len(cm_b) <= 63

    can_a = canary_code_configmap_name(agent_a)
    can_b = canary_code_configmap_name(agent_b)
    assert can_a != can_b
    assert can_a.endswith("-canary") and can_b.endswith("-canary")
    assert len(can_a) <= 63 and len(can_b) <= 63


# The Redis warm-set / active_set race tests that lived here are gone with that state: the
# equivalent invariants (a claimed pod is never re-exposed, crashed pods free their slot) are
# covered against pod labels in test_pool_state_in_kubernetes.py.


def test_canary_scale_from_zero_cold_start_spawns_canary_pod() -> None:
    spec = VoiceAgentSpec(
        image="ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.1.0",
        scaling=ScalingSpec(minAgents=0, maxAgents=5),
        canary=CanarySpec(
            revision="canaryrev1",
            weight=10,
            image="ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.2.0",
        ),
    )
    plan = plan_reconciliation(
        spec=spec,
        pods=[],
        now=1000.0,
        demand=1,
        stable_demand=0,
        canary_demand=1,
    )
    assert plan.canary_pods_to_create == 1
    assert plan.pods_to_create == 0


def test_helm_webrtc_modes_and_control_plane_guards() -> None:
    # Mode A (default): single-port UDP mux 7882 + webhook configured
    docs = render()
    lk_svc = find(docs, "Service", "voiceplane-livekit-server")["spec"]
    assert any(p["port"] == 7882 and p["protocol"] == "UDP" for p in lk_svc["ports"])
    lk_cfg = find(docs, "ConfigMap", "voiceplane-livekit-server")["data"]["config.yaml"]
    assert "udp_port: 7882" in lk_cfg
    assert "/internal/livekit/webhook" in lk_cfg

    # Operator has secrets checksum; PDB protects both active and draining pods
    op_dep = find(docs, "Deployment", "voiceplane-operator")
    assert "checksum/secrets" in op_dep["spec"]["template"]["metadata"]["annotations"]
    pdb = find(docs, "PodDisruptionBudget", "voiceplane-active-calls-pdb")["spec"]
    expr = pdb["selector"]["matchExpressions"][0]
    assert set(expr["values"]) == {"active", "draining"}

    # Operator replicas > 1 without leaderElection fails productionGuard
    render_error("operator.replicas=2", "operator.leaderElection=false", message="leaderElection")

    # Mode B: hostNetwork opt-in sets ClusterFirstWithHostNet on LiveKit, SIP, and Coturn
    _redis_pw = strong_secret()
    docs_host = render(
        "coturn.enabled=true",
        f"coturn.sharedSecret={strong_secret()}",
        "livekit-server.podHostNetwork=true",
        "sip.enabled=true",
        "sip.podHostNetwork=true",
        # SIP needs LiveKit's Redis routing, which livekit-server takes as literals.
        "livekit-server.livekit.redis.address=voiceplane-valkey:6379",
        f"livekit-server.livekit.redis.password={_redis_pw}",
        f"redis.password={_redis_pw}",
        "coturn.hostNetwork=true",
    )
    for name in ("voiceplane-livekit-server", "voiceplane-livekit-sip", "voiceplane-coturn"):
        pod_spec = find(docs_host, "Deployment", name)["spec"]["template"]["spec"]
        assert pod_spec["hostNetwork"] is True
        assert pod_spec["dnsPolicy"] == "ClusterFirstWithHostNet"

    # Dashboard has readOnlyRootFilesystem
    assert container(docs, "voiceplane-dashboard")["securityContext"]["readOnlyRootFilesystem"]

    # Mode C: livekit.enabled=false renders cleanly in clientSideRender without LiveKit keys
    no_lk_base = (
        "platform.clientSideRender=true",
        *API_CIDR,
        "gateway.existingSecret=voiceplane-app",
        f"redis.password={strong_secret()}",
    )
    docs_no_lk = render("livekit-server.enabled=false", base=no_lk_base)
    assert not [d for d in docs_no_lk if "livekit" in d["metadata"]["name"]
                and d["kind"] in ("Deployment", "Service", "ConfigMap")]  # fmt: skip
    render_error("livekit.enabled=false", base=no_lk_base, message="livekit.enabled moved to")
