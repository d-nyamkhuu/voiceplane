"""Pure Pod-Pool Finite State Machine reconciler for VoiceAgent workloads."""

from __future__ import annotations

from dataclasses import dataclass, field

from voiceplane_common.constants import (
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
from voiceplane_common.crd import (
    PoolCounts,
    VoiceAgentSpec,
    compute_canary_revision,
    compute_revision,
)

# Short K8s delete grace period used when the operator deletes a pod whose drain grace or
# maxDuration has already elapsed (M-13), avoiding a second full drainGracePeriodSeconds wait.
_EXPIRED_DELETE_GRACE_SECONDS = 15

_WAITING_ERROR_REASONS: frozenset[str] = frozenset(
    {
        "ImagePullBackOff",
        "ErrImagePull",
        "CreateContainerConfigError",
        "CrashLoopBackOff",
        "InvalidImageName",
    }
)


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
    waiting_reason: str | None = None
    waiting_message: str | None = None
    # Why the bot container terminated, e.g. "Error (exit code 1)"; None if it did not.
    exit_reason: str | None = None
    # Pod-level status.reason (e.g. "Evicted", "Shutdown", "NodeLost"): the pod was removed
    # by the node, not ended by its own container.
    pod_reason: str | None = None

    @classmethod
    def from_k8s_pod(cls, pod: dict) -> PodSnapshot:
        meta = pod.get("metadata", {})
        labels = meta.get("labels") or {}
        annotations = meta.get("annotations") or {}
        status = pod.get("status") or {}

        conditions = status.get("conditions") or []
        ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)

        waiting_reason: str | None = None
        waiting_message: str | None = None
        container_statuses = (
            status.get("containerStatuses") or status.get("container_statuses") or []
        )
        exit_reason: str | None = None
        for cs in container_statuses:
            cs_state = cs.get("state") or {}
            terminated = cs_state.get("terminated")
            if isinstance(terminated, dict) and exit_reason is None:
                code = terminated.get("exitCode", terminated.get("exit_code"))
                exit_reason = f"{terminated.get('reason') or 'Terminated'} (exit code {code})"
            waiting = cs_state.get("waiting")
            if isinstance(waiting, dict):
                reason = waiting.get("reason")
                if reason in _WAITING_ERROR_REASONS:
                    waiting_reason = reason
                    waiting_message = waiting.get("message") or ""
                    break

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

        raw_port = annotations.get(ANNOTATION_POD_PORT, DEFAULT_RUNNER_PORT)
        try:
            runner_port = int(raw_port)
        except (ValueError, TypeError):
            runner_port = DEFAULT_RUNNER_PORT

        return cls(
            name=meta["name"],
            namespace=meta["namespace"],
            revision=labels.get(LABEL_REVISION, ""),
            state=state,
            phase=status.get("phase", "Pending"),
            ready=ready,
            pod_ip=status.get("podIP") or status.get("pod_ip"),
            runner_port=runner_port,
            session_id=labels.get(LABEL_SESSION_ID),
            session_started_at=_parse_float(ANNOTATION_SESSION_STARTED_AT),
            drain_started_at=_parse_float(ANNOTATION_DRAIN_STARTED_AT),
            cooldown_until=_parse_float(ANNOTATION_COOLDOWN_UNTIL),
            deleting=bool(meta.get("deletionTimestamp") or meta.get("deletion_timestamp")),
            waiting_reason=waiting_reason,
            waiting_message=waiting_message,
            exit_reason=exit_reason,
            pod_reason=status.get("reason") or None,
        )


@dataclass
class ReconcilePlan:
    """Concrete actions to apply to Kubernetes and Redis during one reconcile pass."""

    current_revision: str
    canary_revision: str | None = None
    pods_to_create: int = 0
    canary_pods_to_create: int = 0
    pods_to_delete: list[str] = field(default_factory=list)
    pods_to_delete_unconditional: set[str] = field(default_factory=set)
    pods_to_delete_grace_seconds: dict[str, int] = field(default_factory=dict)
    pods_to_mark_warm: list[PodSnapshot] = field(default_factory=list)
    pods_to_mark_draining: list[str] = field(default_factory=list)
    pods_to_sync_warm_redis: list[PodSnapshot] = field(default_factory=list)
    pods_to_remove_warm_redis: list[tuple[str, str]] = field(default_factory=list)  # (pod, rev)
    counts: PoolCounts = field(default_factory=PoolCounts)
    phase: str = "Ready"


def _split_canary_buffer(total_buffer: int, canary_weight: int) -> tuple[int, int]:
    """Split desired warm buffer into (stable_desired, canary_desired)."""
    if total_buffer <= 0 or canary_weight <= 0:
        return total_buffer, 0
    if canary_weight >= 100:
        return 0, total_buffer
    if total_buffer == 1:
        return (0, 1) if canary_weight >= 50 else (1, 0)
    canary_desired = max(1, min(total_buffer - 1, round(total_buffer * (canary_weight / 100.0))))
    return total_buffer - canary_desired, canary_desired


def plan_reconciliation(
    spec: VoiceAgentSpec,
    pods: list[PodSnapshot],
    now: float,
    demand: int = 0,
    *,
    stable_demand: int = 0,
    canary_demand: int = 0,
) -> ReconcilePlan:
    """Compute exact pod pool transitions without performing any I/O.

    Guarantees:
    - Active pods are NEVER evicted on rolling updates (transitioned to DRAINING instead).
    - Active canary pods stay ACTIVE while their canary revision is enabled.
    - Old-revision warm/pending pods are replaced immediately.
    - Idle warm pool is replenished up to `minAgents + demand`, capped by `maxAgents`.
    - When canary is active (weight > 0), warm capacity is split across stable and canary tracks,
      while track-specific cold-start demand (`stable_demand`, `canary_demand`) directly targets
      the requested revision even when `minAgents=0`.
    - Excess warm pods are scaled down only after cooldown expires.
    - Runaway active/draining pods exceeding maxDuration/drainGrace are terminated.
    """
    current_rev = compute_revision(spec)
    canary_rev = compute_canary_revision(spec)
    canary_weight = spec.canary.weight if canary_rev and spec.canary is not None else 0

    valid_revs = {current_rev}
    if canary_rev:
        valid_revs.add(canary_rev)

    plan = ReconcilePlan(current_revision=current_rev, canary_revision=canary_rev)

    current_pending: list[PodSnapshot] = []
    current_warm: list[PodSnapshot] = []
    canary_pending: list[PodSnapshot] = []
    canary_warm: list[PodSnapshot] = []
    active_count = 0
    draining_count = 0
    expired_delete_grace = min(
        _EXPIRED_DELETE_GRACE_SECONDS,
        max(1, spec.session.drainGracePeriodSeconds // 2),
    )

    for pod in pods:
        if pod.deleting:
            plan.pods_to_remove_warm_redis.append((pod.name, pod.revision))
            # M-13: keep counting deleting ACTIVE/DRAINING pods that have not exited yet so
            # maxAgents is never overshot while a terminating pod still carries a live call.
            if pod.phase not in ("Succeeded", "Failed") and pod.state in (
                PodState.ACTIVE,
                PodState.DRAINING,
            ):
                draining_count += 1
            continue

        # 1. Completed, failed, or explicitly terminated pods -> delete
        if pod.phase in ("Succeeded", "Failed") or pod.state == PodState.TERMINATED:
            plan.pods_to_delete.append(pod.name)
            plan.pods_to_delete_unconditional.add(pod.name)
            plan.pods_to_remove_warm_redis.append((pod.name, pod.revision))
            continue

        # 2. Watchdog enforcement for runaway active or draining sessions
        if pod.state == PodState.ACTIVE:
            if (
                pod.session_started_at is not None
                and (now - pod.session_started_at) > spec.session.maxDurationSeconds
            ):
                plan.pods_to_delete.append(pod.name)
                plan.pods_to_delete_unconditional.add(pod.name)
                plan.pods_to_delete_grace_seconds[pod.name] = expired_delete_grace
                # Still running until kubelet stops it; reserve its maxAgents slot (M-13).
                draining_count += 1
                continue

            if pod.revision not in valid_revs:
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
                plan.pods_to_delete_unconditional.add(pod.name)
                plan.pods_to_delete_grace_seconds[pod.name] = expired_delete_grace
            # Still running until kubelet stops it; keep counting against maxAgents (M-13).
            draining_count += 1
            continue

        # 3. Old revision non-active pods (pending or warm) -> recycle immediately
        if pod.revision not in valid_revs:
            plan.pods_to_delete.append(pod.name)
            plan.pods_to_remove_warm_redis.append((pod.name, pod.revision))
            continue

        target_pending = canary_pending if pod.revision == canary_rev else current_pending
        target_warm = canary_warm if pod.revision == canary_rev else current_warm

        # 4. Valid revision PENDING -> promote to WARM once ready with IP
        if pod.state == PodState.PENDING:
            if pod.ready and pod.pod_ip:
                plan.pods_to_mark_warm.append(pod)
                target_warm.append(pod)
            else:
                target_pending.append(pod)
            continue

        # 5. Valid revision WARM -> keep in sync with Redis
        if pod.state == PodState.WARM:
            if pod.ready and pod.pod_ip:
                plan.pods_to_sync_warm_redis.append(pod)
                target_warm.append(pod)
            else:
                plan.pods_to_remove_warm_redis.append((pod.name, pod.revision))
                target_pending.append(pod)

    # 6. Capacity math: keep minAgents + cold-start demand warm, never exceed maxAgents
    occupied = active_count + draining_count
    headroom = max(0, spec.scaling.maxAgents - occupied)
    s_demand = max(0, stable_demand)
    c_demand = max(0, canary_demand)

    if canary_rev:
        unscoped_demand = max(0, demand - s_demand - c_demand)
        remaining_headroom = max(0, headroom - s_demand - c_demand)
        base_buffer = min(spec.scaling.minAgents + unscoped_demand, remaining_headroom)
        # Ensure canary gets at least 1 warm pod when minAgents >= 1 and headroom allows >= 2
        if (
            base_buffer == 1
            and spec.scaling.minAgents >= 1
            and remaining_headroom >= 2
            and canary_weight < 100
        ):
            stable_base, canary_base = 1, 1
        else:
            stable_base, canary_base = _split_canary_buffer(base_buffer, canary_weight)

        stable_desired = stable_base + s_demand
        canary_desired = canary_base + c_demand
        if stable_desired + canary_desired > headroom:
            if headroom <= 0:
                stable_desired, canary_desired = 0, 0
            else:
                total_req = stable_desired + canary_desired
                canary_clamped = round(headroom * (canary_desired / total_req))
                if canary_desired > 0 and stable_desired > 0 and headroom >= 2:
                    canary_clamped = max(1, min(headroom - 1, canary_clamped))
                else:
                    canary_clamped = min(headroom, max(0, canary_clamped))
                canary_desired = canary_clamped
                stable_desired = headroom - canary_desired
    else:
        effective_demand = max(0, demand, s_demand)
        stable_desired = min(spec.scaling.minAgents + effective_demand, headroom)
        canary_desired = 0

    def _reconcile_track(
        desired: int,
        warm_list: list[PodSnapshot],
        pending_list: list[PodSnapshot],
    ) -> int:
        buf = len(warm_list) + len(pending_list)
        if buf < desired:
            return desired - buf
        if len(warm_list) > desired:
            excess = len(warm_list) - desired
            candidates = [
                p
                for p in warm_list
                if p not in plan.pods_to_mark_warm
                and (p.cooldown_until is None or now >= p.cooldown_until)
            ]
            for pod in candidates[:excess]:
                plan.pods_to_delete.append(pod.name)
                plan.pods_to_remove_warm_redis.append((pod.name, pod.revision))
                # POD-4: never re-register a pod in the warm set in the same pass that deletes it
                # (the entry would outlive the pod and claims would hit a dead pod).
                if pod in plan.pods_to_sync_warm_redis:
                    plan.pods_to_sync_warm_redis.remove(pod)
                warm_list.remove(pod)
        return 0

    plan.pods_to_create = _reconcile_track(stable_desired, current_warm, current_pending)
    if canary_rev:
        plan.canary_pods_to_create = _reconcile_track(canary_desired, canary_warm, canary_pending)

    total_pending = len(current_pending) + len(canary_pending)
    total_warm = len(current_warm) + len(canary_warm)
    total_to_create = plan.pods_to_create + plan.canary_pods_to_create

    plan.counts = PoolCounts(
        pending=total_pending + total_to_create,
        warm=total_warm,
        active=active_count,
        draining=draining_count,
        total=total_pending + total_to_create + total_warm + active_count + draining_count,
    )

    if total_to_create > 0 or total_pending > 0:
        plan.phase = "Scaling"
    elif draining_count > 0:
        plan.phase = "Draining"
    else:
        plan.phase = "Ready"

    return plan
