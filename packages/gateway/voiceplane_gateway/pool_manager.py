"""Warm-pod claiming, cold-start waiting and pod release on Kubernetes pod labels.

The pod's ``voiceplane.io/state`` label is the pool's only record
(docs/design/pool-state-in-kubernetes.md). Reads come from this replica's watch cache
(:mod:`voiceplane_gateway.pod_cache`); every write is a JSON Patch that first ``test``s the
state (and, for a session's own pod, the session label), so concurrent Gateway replicas and
the Operator can never both win the same transition.

Cold-start demand is counted here, in memory, per ``(namespace, agent, revision)`` and served
to the Operator at ``GET /internal/pool/demand``; the Operator polls it (KEDA HTTP add-on
pattern) instead of reading counters from Redis.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from voiceplane_common.constants import (
    ANNOTATION_COOLDOWN_UNTIL,
    ANNOTATION_SESSION_STARTED_AT,
    LABEL_SESSION_ID,
    PodState,
    ReusePolicy,
)
from voiceplane_common.crd import VoiceAgentSpec, compute_canary_revision, compute_revision
from voiceplane_common.podstate import SAFE_TO_EVICT_ANNOTATION, transition_ops

from voiceplane_gateway.k8s_client import K8sControlPlane, PodPatchRejected
from voiceplane_gateway.metrics import (
    COLD_START_WAITERS,
    POD_CLAIM_CONFLICTS,
    POD_CLAIM_DURATION,
    REJECTED_429,
)
from voiceplane_gateway.pod_cache import CachedPod, PodCache

logger = logging.getLogger("voiceplane_gateway.pool")

# Upper bound on how long a waiter sleeps between cache checks when no change event fires.
_WAIT_POLL_SECONDS = 1.0

DemandKey = tuple[str, str, str]  # (namespace, agent, revision)


class PoolSaturatedError(Exception):
    """Raised when active sessions have reached maxAgents (maps to HTTP 429)."""


class ColdStartCapacityError(Exception):
    """Too many cold-start waiters on this replica already (HTTP 503 with Retry-After)."""


class PoolNotReadyError(ColdStartCapacityError):
    """The pod watch cache has not finished its first list yet (HTTP 503 with Retry-After)."""


class ColdStartTimeoutError(Exception):
    """Raised when no pod became warm within coldStartTimeoutSeconds (maps to HTTP 504)."""


@dataclass
class ClaimedPod:
    pod_name: str
    namespace: str
    agent_name: str
    revision: str
    pod_ip: str
    runner_port: int
    claim_type: str  # "warm" | "cold"

    @property
    def base_url(self) -> str:
        return f"http://{self.pod_ip}:{self.runner_port}"

    @property
    def ws_base_url(self) -> str:
        return f"ws://{self.pod_ip}:{self.runner_port}"

    @classmethod
    def from_cached(cls, pod: CachedPod, claim_type: str = "warm") -> ClaimedPod:
        return cls(
            pod_name=pod.name,
            namespace=pod.namespace,
            agent_name=pod.agent,
            revision=pod.revision,
            pod_ip=pod.pod_ip or "",
            runner_port=pod.runner_port,
            claim_type=claim_type,
        )


SessionPodLookup = Callable[[str], Awaitable[tuple[str, str] | None]]


def track_revision(spec: VoiceAgentSpec, release_track: str | None) -> str:
    """The revision a release track currently stands for in ``spec``.

    ``"canary"`` is the canary revision, or the stable one once the canary is removed (its
    pods are then drained and only stable pods are created); anything else is stable.
    """
    if release_track == "canary":
        return compute_canary_revision(spec) or compute_revision(spec)
    return compute_revision(spec)


class PoolManager:
    """Claims and releases agent pods with conditional label patches."""

    def __init__(
        self,
        k8s: K8sControlPlane,
        cache: PodCache,
        *,
        session_pod_lookup: SessionPodLookup | None = None,
        max_cold_start_waiters: int = 500,
        cache_sync_timeout_seconds: float = 10.0,
    ) -> None:
        self.k8s = k8s
        self.cache = cache
        self.session_pod_lookup = session_pod_lookup
        self.max_cold_start_waiters = max_cold_start_waiters
        self.cache_sync_timeout_seconds = cache_sync_timeout_seconds
        self._cold_waiters = 0
        self._demand: dict[DemandKey, int] = {}

    # ------------------------------------------------------------- demand

    def demand_snapshot(self) -> list[dict[str, Any]]:
        """Cold-start waiters on this replica, for the Operator's demand poll."""
        return [
            {"namespace": ns, "agent": agent, "revision": rev, "waiters": n}
            for (ns, agent, rev), n in sorted(self._demand.items())
            if n > 0
        ]

    def _add_demand(self, key: DemandKey, delta: int) -> None:
        n = self._demand.get(key, 0) + delta
        if n > 0:
            self._demand[key] = n
        else:
            self._demand.pop(key, None)
        ns, agent, _ = key
        total = sum(v for (n_ns, n_ag, _), v in self._demand.items() if (n_ns, n_ag) == (ns, agent))
        COLD_START_WAITERS.labels(namespace=ns, agent=agent).set(total)

    # -------------------------------------------------------------- claim

    async def _ensure_synced(self) -> None:
        if not await self.cache.wait_synced(self.cache_sync_timeout_seconds):
            raise PoolNotReadyError("Pod cache is still syncing; retry shortly")

    def _check_saturation(self, namespace: str, agent: str, spec: VoiceAgentSpec) -> None:
        if self.cache.occupied(namespace, agent) >= spec.scaling.maxAgents:
            REJECTED_429.labels(agent=agent).inc()
            raise PoolSaturatedError(
                f"Agent '{agent}' reached maxAgents ({spec.scaling.maxAgents})"
            )

    async def _abandon_claim(self, pod: CachedPod, session_id: str) -> None:
        """Undo a claim on a pod that turned out unusable (deleting / not Ready)."""
        ops = transition_ops(
            PodState.ACTIVE,
            PodState.TERMINATED,
            expect_session=session_id,
            remove_labels=(LABEL_SESSION_ID,),
            set_annotations={SAFE_TO_EVICT_ANNOTATION: "true"},
        )
        with contextlib.suppress(Exception):
            raw = await self.k8s.json_patch_pod(pod.name, pod.namespace, ops)
            if raw is not None:
                self.cache.observe(raw)

    async def _claim_one(self, pod: CachedPod, session_id: str) -> CachedPod | None:
        """Try to flip one warm pod to ACTIVE for ``session_id``; the claimed pod or None."""
        ops = transition_ops(
            PodState.WARM,
            PodState.ACTIVE,
            expect_revision=pod.revision,
            set_labels={LABEL_SESSION_ID: session_id},
            set_annotations={
                ANNOTATION_SESSION_STARTED_AT: str(time.time()),
                SAFE_TO_EVICT_ANNOTATION: "false",
            },
        )
        try:
            raw = await self.k8s.json_patch_pod(pod.name, pod.namespace, ops)
        except PodPatchRejected as exc:
            # A 422 is a failed `test` (another writer won) or a broken patch; the message is
            # not a contract, so look at the pod: if what we tested no longer holds, we lost.
            fresh = await self._fresh(pod.namespace, pod.name)
            if fresh is None:
                POD_CLAIM_CONFLICTS.labels(reason="gone").inc()
            elif fresh.state != PodState.WARM.value or fresh.revision != pod.revision:
                POD_CLAIM_CONFLICTS.labels(reason="lost_race").inc()
            else:
                POD_CLAIM_CONFLICTS.labels(reason="invalid_patch").inc()
                logger.error("Claim patch for %s/%s is invalid: %s", pod.namespace, pod.name, exc)
            return None
        except Exception as exc:  # noqa: BLE001 - unknown outcome: read back and decide
            logger.warning(
                "Claim of %s/%s had an unknown outcome (%s); reading it back",
                pod.namespace,
                pod.name,
                exc,
            )
            raw = await self.k8s.read_pod_raw(pod.name, pod.namespace)
            if raw is None:
                return None
            current = CachedPod.from_raw(raw)
            if current.session_id != session_id:
                self.cache.observe(raw)
                return None
        if raw is None:
            POD_CLAIM_CONFLICTS.labels(reason="gone").inc()
            return None
        claimed = self.cache.observe(raw) or CachedPod.from_raw(raw)
        # The label test cannot see a pod being deleted by someone else (node drain,
        # eviction, kubectl): check the pod we actually got.
        if claimed.deleting or not claimed.ready or not claimed.pod_ip:
            POD_CLAIM_CONFLICTS.labels(reason="terminating").inc()
            logger.info("Claimed pod %s/%s is not usable; giving it up", pod.namespace, pod.name)
            await self._abandon_claim(claimed, session_id)
            return None
        return claimed

    async def _agent_uid(self, namespace: str, agent: str) -> str | None:
        """The VoiceAgent's uid, which a claimable pod's ownerReference must name."""
        try:
            return await self.k8s.get_agent_uid_cached(agent, namespace=namespace)
        except Exception as exc:  # noqa: BLE001 - fail closed: no uid, no candidates
            logger.warning("Could not read the uid of agent %s/%s: %s", namespace, agent, exc)
            return None

    async def _claim_warm(
        self, namespace: str, agent: str, revision: str, session_id: str
    ) -> CachedPod | None:
        owner_uid = await self._agent_uid(namespace, agent)
        for pod in self.cache.warm_candidates(namespace, agent, revision, owner_uid=owner_uid):
            claimed = await self._claim_one(pod, session_id)
            if claimed is not None:
                return claimed
        return None

    async def _current_spec(
        self, namespace: str, agent: str, fallback: VoiceAgentSpec
    ) -> VoiceAgentSpec:
        with contextlib.suppress(Exception):
            fresh = await self.k8s.get_agent_cached(agent, namespace=namespace)
            if fresh is not None:
                return fresh.spec
        return fallback

    async def claim_pod(
        self,
        namespace: str,
        agent: str,
        spec: VoiceAgentSpec,
        session_id: str,
        target_revision: str | None = None,
        release_track: str | None = None,
    ) -> ClaimedPod:
        """Claim a warm pod, or record cold-start demand and wait for one to become warm.

        The revision to claim is ``target_revision`` if given, else the spec's stable one.
        A cold-start waiter re-reads the spec and follows a rollout that happens while it
        waits: always without ``target_revision``, and with one when ``release_track``
        (``"stable"`` / ``"canary"``) says which revision it stands for, so a changed or
        removed canary does not leave the waiter on a revision the Operator never creates.
        Only a bare ``target_revision`` (no track) stays pinned.
        """
        t0 = time.perf_counter()
        await self._ensure_synced()
        revision = target_revision or compute_revision(spec)
        follow_spec = target_revision is None or release_track in ("stable", "canary")

        self._check_saturation(namespace, agent, spec)
        claimed = await self._claim_warm(namespace, agent, revision, session_id)
        if claimed is not None:
            POD_CLAIM_DURATION.labels(agent=agent, claim_type="warm").observe(
                time.perf_counter() - t0
            )
            return ClaimedPod.from_cached(claimed, "warm")

        logger.info(
            "No warm pods for %s/%s (rev=%s); waiting for a cold start", namespace, agent, revision
        )
        if self._cold_waiters >= self.max_cold_start_waiters:
            raise ColdStartCapacityError(
                f"Too many sessions are waiting for a cold start on this replica "
                f"({self._cold_waiters}); retry shortly"
            )
        deadline = time.monotonic() + spec.scaling.coldStartTimeoutSeconds
        demand_key: DemandKey = (namespace, agent, revision)
        self._cold_waiters += 1
        self._add_demand(demand_key, 1)
        try:
            while time.monotonic() < deadline:
                # Take the change event before looking, so a pod turning warm in between
                # still wakes this waiter.
                changed = self.cache.change_event(namespace, agent)
                if follow_spec:
                    # Follow a rollout that happens while this call waits.
                    current = await self._current_spec(namespace, agent, spec)
                    new_rev = track_revision(current, release_track)
                    if new_rev != revision:
                        self._add_demand(demand_key, -1)
                        revision, spec = new_rev, current
                        demand_key = (namespace, agent, revision)
                        self._add_demand(demand_key, 1)
                self._check_saturation(namespace, agent, spec)
                claimed = await self._claim_warm(namespace, agent, revision, session_id)
                if claimed is not None:
                    POD_CLAIM_DURATION.labels(agent=agent, claim_type="cold").observe(
                        time.perf_counter() - t0
                    )
                    return ClaimedPod.from_cached(claimed, "cold")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        changed.wait(), timeout=min(_WAIT_POLL_SECONDS, remaining)
                    )
            raise ColdStartTimeoutError(
                f"Timed out waiting {spec.scaling.coldStartTimeoutSeconds}s for agent '{agent}' pod"
            )
        finally:
            self._cold_waiters -= 1
            self._add_demand(demand_key, -1)

    # ------------------------------------------------------------ lookups

    async def get_session_pod(self, session_id: str) -> ClaimedPod | None:
        """The pod currently carrying ``session_id`` (ACTIVE or DRAINING), or None.

        Served from the watch cache. On a miss (another replica claimed the pod and this
        replica's watch has not caught up yet) the pod named in the session record is read
        once from the API server.
        """
        pod = self.cache.by_session(session_id)
        if pod is not None and pod.state in (PodState.ACTIVE.value, PodState.DRAINING.value):
            return ClaimedPod.from_cached(pod)
        if pod is not None or self.session_pod_lookup is None or not self.k8s.connected:
            return None
        located = await self.session_pod_lookup(session_id)
        if located is None:
            return None
        namespace, pod_name = located
        raw = await self.k8s.read_pod_raw(pod_name, namespace)
        if raw is None:
            return None
        fresh = self.cache.observe(raw) or CachedPod.from_raw(raw)
        if fresh.session_id != session_id or fresh.state not in (
            PodState.ACTIVE.value,
            PodState.DRAINING.value,
        ):
            return None
        return ClaimedPod.from_cached(fresh)

    # ------------------------------------------------------------ release

    async def _reusable_revisions(self, namespace: str, agent: str) -> set[str]:
        with contextlib.suppress(Exception):
            current = await self.k8s.get_agent_cached(agent, namespace=namespace)
            if current is not None:
                revs = {compute_revision(current.spec)}
                canary = compute_canary_revision(current.spec)
                if canary:
                    revs.add(canary)
                return revs
        return set()

    async def _fresh(self, namespace: str, pod_name: str) -> CachedPod | None:
        raw = await self.k8s.read_pod_raw(pod_name, namespace)
        return (self.cache.observe(raw) or CachedPod.from_raw(raw)) if raw is not None else None

    async def release_pod(
        self,
        session_id: str,
        namespace: str,
        agent: str,
        pod_name: str,
        revision: str,
        reuse_policy: ReusePolicy = ReusePolicy.NEVER,
        cooldown_seconds: int = 300,
    ) -> bool:
        """End ``session_id``'s hold on its pod: recycle it, or return it warm for reuse.

        Returns ``False`` (and leaves the pod alone) when ``session_id`` no longer owns
        ``pod_name``, e.g. a delayed callback after Cooldown reuse handed it to another
        call: the patch ``test``s the session label, so it cannot free someone else's pod.
        A pod that no longer exists counts as released.
        """
        if not self.k8s.connected:
            return True
        pod = self.cache.get(namespace, pod_name)
        if pod is None or pod.session_id != session_id:
            # The cache may lag this replica's peers; decide on the live object.
            pod = await self._fresh(namespace, pod_name)
            if pod is None:
                return True
        for _attempt in range(3):
            if pod.session_id != session_id:
                logger.warning(
                    "Ignoring release of pod %s/%s by session %s: no longer its owner",
                    namespace,
                    pod_name,
                    session_id,
                )
                return False
            if pod.state not in (PodState.ACTIVE.value, PodState.DRAINING.value):
                return False
            expected = PodState(pod.state)
            reuse = (
                reuse_policy == ReusePolicy.COOLDOWN
                and expected == PodState.ACTIVE
                and not pod.deleting
                and bool(revision)
                and revision in await self._reusable_revisions(namespace, agent)
            )
            if reuse:
                ops = transition_ops(
                    expected,
                    PodState.WARM,
                    expect_session=session_id,
                    remove_labels=(LABEL_SESSION_ID,),
                    set_annotations={
                        ANNOTATION_COOLDOWN_UNTIL: str(time.time() + cooldown_seconds),
                        SAFE_TO_EVICT_ANNOTATION: "true",
                    },
                )
            else:
                ops = transition_ops(
                    expected,
                    PodState.TERMINATED,
                    expect_session=session_id,
                    remove_labels=(LABEL_SESSION_ID,),
                    set_annotations={SAFE_TO_EVICT_ANNOTATION: "true"},
                )
            try:
                raw = await self.k8s.json_patch_pod(pod_name, namespace, ops)
            except PodPatchRejected as exc:
                refreshed = await self._fresh(namespace, pod_name)
                if refreshed is None:
                    return True
                if refreshed.session_id == session_id and refreshed.state == expected.value:
                    # Everything we tested still holds: the patch itself is broken.
                    POD_CLAIM_CONFLICTS.labels(reason="invalid_patch").inc()
                    logger.error("Release patch for %s/%s is invalid: %s", namespace, pod_name, exc)
                    raise
                # Someone moved the pod meanwhile (e.g. the Operator marked it DRAINING):
                # retry against its real state (or stop if it is no longer ours).
                POD_CLAIM_CONFLICTS.labels(reason="lost_race").inc()
                pod = refreshed
                continue
            if raw is not None:
                self.cache.observe(raw)
            return True
        raise RuntimeError(f"Release of pod {namespace}/{pod_name} kept conflicting")
