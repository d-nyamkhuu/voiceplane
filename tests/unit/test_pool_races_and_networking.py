"""Unit tests for warm-pool race fixes, active_set GC, canary cold-start, and Helm media modes."""

from __future__ import annotations

import time

import fakeredis.aioredis
from helm_render import API_CIDR, container, find, render, render_error, strong_secret
from voiceplane_common.constants import canary_code_configmap_name, code_configmap_name
from voiceplane_common.crd import CanarySpec, ScalingSpec, VoiceAgentSpec, compute_revision
from voiceplane_common.state import agent_active_set_key, warm_pool_key
from voiceplane_gateway.pool_manager import PoolManager
from voiceplane_operator.reconciler import plan_reconciliation
from voiceplane_operator.redis_sync import OperatorRedisSync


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


async def test_operator_sync_never_readds_claimed_pod_to_warm_pool(k8s) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        op_sync = OperatorRedisSync(redis)
        pool = PoolManager(redis=redis, k8s=k8s)
        spec = VoiceAgentSpec(image="ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.1.0")
        rev = compute_revision(spec)
        ns, agent, pod = "voiceplane-agents", "support", "support-abc-001"

        await op_sync.set_current_revision(ns, agent, rev)
        registered = await op_sync.register_warm_pod(
            namespace=ns,
            agent=agent,
            revision=rev,
            pod_name=pod,
            pod_ip="10.244.0.15",
            runner_port=8080,
        )
        assert registered is True

        # Gateway atomically claims pod-1 before Operator finishes syncing stale K8s snapshot
        claimed = await pool.claim_pod(ns, agent, spec, session_id="sess-1")
        assert claimed.pod_name == pod
        assert await op_sync.is_pod_claimed(ns, agent, pod) is True

        # Stale Operator sync MUST refuse to put claimed pod back into warm_pool_key
        re_added = await op_sync.register_warm_pod(
            namespace=ns,
            agent=agent,
            revision=rev,
            pod_name=pod,
            pod_ip="10.244.0.15",
            runner_port=8080,
        )
        assert re_added is False
        assert await redis.smembers(warm_pool_key(ns, agent, rev)) == set()
    finally:
        await redis.aclose()


async def test_active_set_reconciliation_preserves_inflight_and_evicts_crashed_pods(k8s) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        op_sync = OperatorRedisSync(redis)
        pool = PoolManager(redis=redis, k8s=k8s)
        spec = VoiceAgentSpec(
            image="ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.1.0",
            scaling=ScalingSpec(minAgents=0, maxAgents=1),
        )
        rev = compute_revision(spec)
        ns, agent = "voiceplane-agents", "capped-agent"
        await op_sync.set_current_revision(ns, agent, rev)
        await op_sync.register_warm_pod(ns, agent, rev, "pod-crashed", "10.244.0.20", 8080)

        now = time.time()
        await pool.claim_pod(ns, agent, spec, session_id="sess-crash")
        assert await redis.scard(agent_active_set_key(ns, agent)) == 1

        # Within 15s grace window, even if K8s snapshot hasn't observed ACTIVE label yet, keep it
        evicted_early = await op_sync.reconcile_active_set(
            ns, agent, live_active_or_draining_pods=set(), now=now + 2.0, grace_seconds=15.0
        )
        assert evicted_early == []
        assert await redis.scard(agent_active_set_key(ns, agent)) == 1

        # Past grace window with pod gone/crashed from K8s, evict leaked slot so agent isn't bricked
        evicted_late = await op_sync.reconcile_active_set(
            ns, agent, live_active_or_draining_pods=set(), now=now + 25.0, grace_seconds=15.0
        )
        assert evicted_late == ["pod-crashed"]
        assert await redis.scard(agent_active_set_key(ns, agent)) == 0

        # New warm pod can now be claimed without 429 PoolSaturatedError
        await op_sync.register_warm_pod(ns, agent, rev, "pod-fresh", "10.244.0.21", 8080)
        claimed = await pool.claim_pod(ns, agent, spec, session_id="sess-ok")
        assert claimed.pod_name == "pod-fresh"
    finally:
        await redis.aclose()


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
    pdb = find(docs, "PodDisruptionBudget", "voiceplane-active-agents")["spec"]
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
