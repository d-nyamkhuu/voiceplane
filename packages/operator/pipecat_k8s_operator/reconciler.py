"""Pure Pod-Pool Finite State Machine reconciler for PipecatAgent workloads."""

from __future__ import annotations

from dataclasses import dataclass, field

from pipecat_k8s_common.constants import (
    ANNOTATION_COOLDOWN_UNTIL,
    ANNOTATION_DRAIN_STARTED_AT,
    ANNOTATION_POD_PORT,
    ANNOTATION_SESSION_STARTED_AT,
    DEFAULT_RUNNER_PORT,
    LABEL_REVISION,
    LABEL_SESSION_ID,
    LABEL_STATE,
    PodState,
)
from pipecat_k8s_common.crd import PipecatAgentSpec, PoolCounts, compute_revision


@dataclass
class PodSnapshot:
    """Lightweight immutable view of a Kubernetes Pod used by the FSM reconciler."""

    name: str
    namespace: str
    revision: str
    state: PodState
    phase: str  # Pending | Running | Succeeded | Failed | Unknown
    ready: bool
    pod_ip: str | None = None
    runner_port: int = DEFAULT_RUNNER_PORT
    session_id: str | None = None
    session_started_at: float | None = None
    drain_started_at: float | None = None
    cooldown_until: float | None = None
    deleting: bool = False

    @classmethod
    def from_k8s_pod(cls, pod: dict) -> PodSnapshot:
        meta = pod.get("metadata", {})
        labels = meta.get("labels") or {}
        annotations = meta.get("annotations") or {}
        status = pod.get("status") or {}

        conditions = status.get("conditions") or []
        ready = any(
            c.get("type") == "Ready" and c.get("status") == "True" for c in conditions
        )

        raw_state = labels.get(LABEL_STATE, PodState.PENDING.value)
        try:
            state = PodState(raw_state)
        except ValueError:
            state = PodState.PENDING

        def _parse_float(key: str) -> float | None:
            val = annotations.get(key)
            if not val:
                return None
            try:
                return float(val)
            except ValueError:
                return None

        return cls(
            name=meta["name"],
            namespace=meta["namespace"],
            revision=labels.get(LABEL_REVISION, ""),
            state=state,
            phase=status.get("phase", "Pending"),
            ready=ready,
            pod_ip=status.get("podIP") or status.get("pod_ip"),
            runner_port=int(annotations.get(ANNOTATION_POD_PORT, DEFAULT_RUNNER_PORT)),
            session_id=labels.get(LABEL_SESSION_ID),
            session_started_at=_parse_float(ANNOTATION_SESSION_STARTED_AT),
            drain_started_at=_parse_float(ANNOTATION_DRAIN_STARTED_AT),
            cooldown_until=_parse_float(ANNOTATION_COOLDOWN_UNTIL),
            deleting=bool(meta.get("deletionTimestamp") or meta.get("deletion_timestamp")),
        )


@dataclass
class ReconcilePlan:
    """Concrete actions to apply to Kubernetes and Redis during one reconcile pass."""

    current_revision: str
    pods_to_create: int = 0
    pods_to_delete: list[str] = field(default_factory=list)
    pods_to_mark_warm: list[PodSnapshot] = field(default_factory=list)
    pods_to_mark_draining: list[str] = field(default_factory=list)
    pods_to_sync_warm_redis: list[PodSnapshot] = field(default_factory=list)
    pods_to_remove_warm_redis: list[tuple[str, str]] = field(default_factory=list)  # (pod, rev)
    counts: PoolCounts = field(default_factory=PoolCounts)
    phase: str = "Ready"


def plan_reconciliation(
    spec: PipecatAgentSpec,
    pods: list[PodSnapshot],
    now: float,
    demand: int = 0,
) -> ReconcilePlan:
    """Compute exact pod pool transitions without performing any I/O.

    Guarantees:
    - Active pods are NEVER evicted on rolling updates (transitioned to DRAINING instead).
    - Old-revision warm/pending pods are replaced immediately.
    - Idle warm pool is replenished up to `minAgents + demand`, capped by `maxAgents`.
    - Excess warm pods are scaled down only after cooldown expires.
    - Runaway active/draining pods exceeding maxDuration/drainGrace are terminated.
    """
    current_rev = compute_revision(spec)
    plan = ReconcilePlan(current_revision=current_rev)

    current_pending: list[PodSnapshot] = []
    current_warm: list[PodSnapshot] = []
    active_count = 0
    draining_count = 0

    for pod in pods:
        if pod.deleting:
            plan.pods_to_remove_warm_redis.append((pod.name, pod.revision))
            continue

        # 1. Completed, failed, or explicitly terminated pods -> delete
        if pod.phase in ("Succeeded", "Failed") or pod.state == PodState.TERMINATED:
            plan.pods_to_delete.append(pod.name)
            plan.pods_to_remove_warm_redis.append((pod.name, pod.revision))
            continue

        # 2. Watchdog enforcement for runaway active or draining sessions
        if pod.state == PodState.ACTIVE:
            if (
                pod.session_started_at is not None
                and (now - pod.session_started_at) > spec.session.maxDurationSeconds
            ):
                plan.pods_to_delete.append(pod.name)
                continue

            if pod.revision != current_rev:
                # Zero-downtime rolling update: drain active old-revision pod without killing call
                plan.pods_to_mark_draining.append(pod.name)
                draining_count += 1
            else:
                active_count += 1
            continue

        if pod.state == PodState.DRAINING:
            exceeded_drain = (
                pod.drain_started_at is not None
                and (now - pod.drain_started_at) > spec.session.drainGracePeriodSeconds
            )
            exceeded_session = (
                pod.session_started_at is not None
                and (now - pod.session_started_at) > spec.session.maxDurationSeconds
            )
            if exceeded_drain or exceeded_session:
                plan.pods_to_delete.append(pod.name)
            else:
                draining_count += 1
            continue

        # 3. Old revision non-active pods (pending or warm) -> recycle immediately
        if pod.revision != current_rev:
            plan.pods_to_delete.append(pod.name)
            plan.pods_to_remove_warm_redis.append((pod.name, pod.revision))
            continue

        # 4. Current revision PENDING -> promote to WARM once ready with IP
        if pod.state == PodState.PENDING:
            if pod.ready and pod.pod_ip:
                plan.pods_to_mark_warm.append(pod)
                current_warm.append(pod)
            else:
                current_pending.append(pod)
            continue

        # 5. Current revision WARM -> keep in sync with Redis
        if pod.state == PodState.WARM:
            if pod.ready and pod.pod_ip:
                plan.pods_to_sync_warm_redis.append(pod)
                current_warm.append(pod)
            else:
                plan.pods_to_remove_warm_redis.append((pod.name, pod.revision))
                current_pending.append(pod)

    # 6. Capacity math: keep minAgents + cold-start demand warm, never exceed maxAgents
    occupied = active_count + draining_count
    headroom = max(0, spec.scaling.maxAgents - occupied)
    desired_buffer = min(spec.scaling.minAgents + max(0, demand), headroom)
    current_buffer = len(current_warm) + len(current_pending)

    if current_buffer < desired_buffer:
        plan.pods_to_create = desired_buffer - current_buffer
    elif len(current_warm) > desired_buffer:
        # Scale down excess warm pods whose cooldown has elapsed
        excess = len(current_warm) - desired_buffer
        candidates = [
            p
            for p in current_warm
            if p not in plan.pods_to_mark_warm
            and (p.cooldown_until is None or now >= p.cooldown_until)
        ]
        for pod in candidates[:excess]:
            plan.pods_to_delete.append(pod.name)
            plan.pods_to_remove_warm_redis.append((pod.name, pod.revision))
            current_warm.remove(pod)

    plan.counts = PoolCounts(
        pending=len(current_pending) + plan.pods_to_create,
        warm=len(current_warm),
        active=active_count,
        draining=draining_count,
        total=len(current_pending) + len(current_warm) + active_count + draining_count,
    )

    if plan.pods_to_create > 0 or len(current_pending) > 0:
        plan.phase = "Scaling"
    elif draining_count > 0:
        plan.phase = "Draining"
    else:
        plan.phase = "Ready"

    return plan
