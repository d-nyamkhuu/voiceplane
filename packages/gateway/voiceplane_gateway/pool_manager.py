"""Atomic Redis warm-pod claiming, cold-start wakeup waiting, and pod release."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from kubernetes_asyncio.client.exceptions import ApiException
from redis.asyncio import Redis
from voiceplane_common.constants import PodState, ReusePolicy
from voiceplane_common.crd import VoiceAgentSpec, compute_revision
from voiceplane_common.state import (
    CLAIM_WARM_POD_LUA,
    DECR_DEMAND_FLOOR_LUA,
    DEMAND_CHANNEL,
    POD_READY_CHANNEL_PREFIX,
    REGISTER_WARM_POD_LUA,
    RELEASE_POD_LUA,
    active_session_key,
    agent_active_set_key,
    agent_canary_revision_key,
    agent_revision_key,
    demand_counter_key,
    pod_meta_key,
    pod_owner_key,
    pod_ready_channel,
    revision_demand_counter_key,
    warm_pool_key,
)

from voiceplane_gateway.k8s_client import K8sControlPlane
from voiceplane_gateway.metrics import POD_CLAIM_DURATION, REJECTED_429

logger = logging.getLogger("voiceplane_gateway.pool")

# Ghost warm entries (pods deleted behind Redis's back) skipped per claim before giving up.
_MAX_GHOST_SKIPS = 3


class PoolSaturatedError(Exception):
    """Raised when active sessions have reached maxAgents (maps to HTTP 429)."""


class ColdStartCapacityError(Exception):
    """Too many cold-start waiters on this replica already (HTTP 503 with Retry-After)."""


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


class PoolManager:
    """Coordinates sub-10ms warm pod claiming and cold-start wakeups with the Operator."""

    def __init__(
        self, redis: Redis, k8s: K8sControlPlane, *, max_cold_start_waiters: int = 500
    ) -> None:
        self.redis = redis
        self.k8s = k8s
        self.max_cold_start_waiters = max_cold_start_waiters
        self._cold_waiters = 0
        # One pod-ready subscription per replica (run_ready_listener) fans out to in-process
        # events, instead of every cold-start waiter holding its own Redis connection.
        self._ready_events: dict[str, set[asyncio.Event]] = {}
        self._claim_script = self.redis.register_script(CLAIM_WARM_POD_LUA)
        self._release_script = self.redis.register_script(RELEASE_POD_LUA)
        self._register_script = self.redis.register_script(REGISTER_WARM_POD_LUA)
        self._decr_demand_script = self.redis.register_script(DECR_DEMAND_FLOOR_LUA)

    async def _try_claim_once(
        self,
        namespace: str,
        agent: str,
        revision: str,
        session_id: str,
        max_agents: int,
        session_ttl: int,
    ) -> tuple[str, dict[str, Any] | None]:
        res = await self._claim_script(
            keys=[
                warm_pool_key(namespace, agent, revision),
                active_session_key(session_id),
                agent_active_set_key(namespace, agent),
            ],
            args=[
                session_id,
                str(session_ttl),
                str(max_agents),
                namespace,
                agent,
                revision,
                str(int(time.time())),
            ],
        )
        status = res[0]
        if status == "OK":
            meta = json.loads(res[2])
            return "OK", meta
        return status, None

    async def _claim(
        self,
        namespace: str,
        agent: str,
        spec: VoiceAgentSpec,
        session_id: str,
        revision: str,
        claim_type: str,
        started: float,
    ) -> ClaimedPod | None:
        """One claim attempt: the claimed pod (marked ACTIVE), or ``None`` if none is warm.

        Raises :class:`PoolSaturatedError` when the agent is at ``maxAgents``.
        """
        for _ in range(_MAX_GHOST_SKIPS + 1):
            status, meta = await self._try_claim_once(
                namespace=namespace,
                agent=agent,
                revision=revision,
                session_id=session_id,
                max_agents=spec.scaling.maxAgents,
                session_ttl=spec.session.maxDurationSeconds + 120,
            )
            if status == "FULL":
                REJECTED_429.labels(agent=agent).inc()
                raise PoolSaturatedError(
                    f"Agent '{agent}' reached maxAgents ({spec.scaling.maxAgents})"
                )
            if status != "OK" or meta is None:
                return None
            try:
                exists = await self.k8s.patch_pod_state(
                    pod_name=meta["podName"],
                    state=PodState.ACTIVE,
                    namespace=namespace,
                    session_id=session_id,
                )
            except BaseException:
                # Roll back Redis ownership/active_set so a failed patch never leaks a
                # maxAgents slot, and never leaves a claimed pod still labelled warm.
                await self._rollback_claim(namespace, agent, meta["podName"], session_id)
                raise
            if exists:
                break
            # A warm-set entry for a pod that is already gone: drop it and try the next one.
            logger.warning(
                "Warm pod %s/%s no longer exists; dropping it from the pool",
                namespace,
                meta["podName"],
            )
            await self._rollback_claim(namespace, agent, meta["podName"], session_id)
            with contextlib.suppress(Exception):
                await self.redis.delete(pod_meta_key(namespace, meta["podName"]))
        else:
            return None
        POD_CLAIM_DURATION.labels(agent=agent, claim_type=claim_type).observe(
            time.perf_counter() - started
        )
        return ClaimedPod(
            pod_name=meta["podName"],
            namespace=namespace,
            agent_name=agent,
            revision=meta.get("revision", revision),
            pod_ip=meta["podIp"],
            runner_port=int(meta.get("runnerPort", spec.runnerPort)),
            claim_type=claim_type,
        )

    async def run_ready_listener(self) -> None:
        """Subscribe once to every agent's pod-ready channel and wake matching waiters.

        Waiters also poll the claim script every 0.5 s, so a dropped subscription only costs
        latency; the loop resubscribes after an error.
        """
        while True:
            pubsub = self.redis.pubsub()
            try:
                await pubsub.psubscribe(f"{POD_READY_CHANNEL_PREFIX}:*")
                while True:
                    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                    if not msg or msg.get("type") not in ("pmessage", "message"):
                        continue
                    channel = msg.get("channel")
                    if isinstance(channel, bytes):
                        channel = channel.decode()
                    for event in self._ready_events.get(str(channel), ()):
                        event.set()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Pod-ready listener failed; resubscribing: %s", exc)
                await asyncio.sleep(1.0)
            finally:
                with contextlib.suppress(Exception):
                    await pubsub.aclose()

    async def _rollback_claim(
        self, namespace: str, agent: str, pod_name: str, session_id: str
    ) -> None:
        with contextlib.suppress(Exception):
            await self._release_script(
                keys=[
                    active_session_key(session_id),
                    agent_active_set_key(namespace, agent),
                    pod_owner_key(namespace, pod_name),
                ],
                args=[pod_name, session_id, namespace],
            )

    async def recycle_if_unowned(
        self,
        namespace: str,
        pod_name: str,
        *,
        agent: str | None = None,
        revision: str | None = None,
    ) -> bool:
        """Label a pod TERMINATED if nothing owns it and it isn't back in the warm pool (H-6).

        Used to finish a release whose Redis half succeeded but whose label patch failed.
        Checks ownership, active-set membership, and warm-pool membership (never treating a
        lingering ``pod_meta_key`` as active ownership), verifies the pod is not already
        ``WARM`` in Kubernetes, then deletes ``pod_meta_key`` and patches ``TERMINATED``.
        """
        if await self.redis.exists(pod_owner_key(namespace, pod_name)):
            return False

        agents_to_check: list[str] = []
        warm_pairs: list[tuple[str, str]] = []
        if agent:
            agents_to_check.append(agent)
            if revision:
                warm_pairs.append((agent, revision))

        meta_raw = await self.redis.get(pod_meta_key(namespace, pod_name))
        if meta_raw:
            with contextlib.suppress(Exception):
                meta = json.loads(meta_raw)
                if isinstance(meta, dict):
                    m_agent = meta.get("agentName")
                    m_rev = meta.get("revision")
                    if isinstance(m_agent, str) and m_agent:
                        if m_agent not in agents_to_check:
                            agents_to_check.append(m_agent)
                        if isinstance(m_rev, str) and m_rev and (m_agent, m_rev) not in warm_pairs:
                            warm_pairs.append((m_agent, m_rev))

        async def _still_in_use() -> bool:
            if await self.redis.exists(pod_owner_key(namespace, pod_name)):
                return True
            for ag in agents_to_check:
                if await self.redis.sismember(agent_active_set_key(namespace, ag), pod_name):
                    return True
            for ag, rev in warm_pairs:
                if await self.redis.sismember(warm_pool_key(namespace, ag, rev), pod_name):
                    return True
            return False

        if await _still_in_use():
            return False

        rv: str | None = None
        if getattr(self.k8s, "connected", False):
            read_state_rv = getattr(self.k8s, "get_pod_state_and_version", None)
            if callable(read_state_rv):
                found = await read_state_rv(pod_name, namespace=namespace)
                if found is None:
                    await self.redis.delete(pod_meta_key(namespace, pod_name))
                    return False
                cur_state, rv = found
                if cur_state == PodState.WARM:
                    return False
            elif callable(getattr(self.k8s, "list_pods", None)):
                pods = await self.k8s.list_pods(agent_name=agent, namespace=namespace)
                matched = next((p for p in pods if p.name == pod_name), None)
                if matched is not None and matched.state == PodState.WARM.value:
                    return False

        if await _still_in_use():
            return False

        await self.redis.delete(pod_meta_key(namespace, pod_name))
        if rv is not None:
            try:
                await self.k8s.patch_pod_state(
                    pod_name=pod_name,
                    state=PodState.TERMINATED,
                    namespace=namespace,
                    resource_version=rv,
                )
            except ApiException as exc:
                if exc.status == 409:
                    return False
                raise
        else:
            await self.k8s.patch_pod_state(
                pod_name=pod_name, state=PodState.TERMINATED, namespace=namespace
            )
        return True

    async def claim_pod(
        self,
        namespace: str,
        agent: str,
        spec: VoiceAgentSpec,
        session_id: str,
        target_revision: str | None = None,
    ) -> ClaimedPod:
        """Atomically claim a pre-warmed pod, or trigger and wait for a cold-start pod."""
        t0 = time.perf_counter()
        revision = (
            target_revision
            or await self.redis.get(agent_revision_key(namespace, agent))
            or compute_revision(spec)
        )

        # Fast path: claim from warm pool (<10ms)
        claimed = await self._claim(namespace, agent, spec, session_id, revision, "warm", t0)
        if claimed is not None:
            return claimed

        # Cold-start path: signal Operator and wait for a pod to become WARM
        logger.info(
            "No warm pods for %s/%s (rev=%s); triggering cold-start demand",
            namespace,
            agent,
            revision,
        )
        if self._cold_waiters >= self.max_cold_start_waiters:
            raise ColdStartCapacityError(
                f"Too many sessions are waiting for a cold start on this replica "
                f"({self._cold_waiters}); retry shortly"
            )
        demand_key = demand_counter_key(namespace, agent)
        rev_demand_key = revision_demand_counter_key(namespace, agent, revision)
        demand_ttl = spec.scaling.coldStartTimeoutSeconds + 30
        demand_inc = False
        rev_demand_inc = False
        channel = pod_ready_channel(namespace, agent)
        ready = asyncio.Event()
        self._ready_events.setdefault(channel, set()).add(ready)
        self._cold_waiters += 1
        try:
            await self.redis.incr(demand_key)
            demand_inc = True
            await self.redis.expire(demand_key, demand_ttl)
            await self.redis.incr(rev_demand_key)
            rev_demand_inc = True
            await self.redis.expire(rev_demand_key, demand_ttl)
            await self.redis.publish(
                DEMAND_CHANNEL,
                json.dumps(
                    {
                        "namespace": namespace,
                        "agent": agent,
                        "sessionId": session_id,
                        "revision": revision,
                    }
                ),
            )

            deadline = time.monotonic() + spec.scaling.coldStartTimeoutSeconds
            while time.monotonic() < deadline:
                # Re-check revision in case an update occurred during cold start (unless pinned)
                current_rev = (
                    target_revision
                    or await self.redis.get(agent_revision_key(namespace, agent))
                    or revision
                )
                claimed = await self._claim(
                    namespace, agent, spec, session_id, current_rev, "cold", t0
                )
                if claimed is not None:
                    return claimed

                remaining = max(0.05, min(0.5, deadline - time.monotonic()))
                ready.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(ready.wait(), timeout=remaining)

            raise ColdStartTimeoutError(
                f"Timed out waiting {spec.scaling.coldStartTimeoutSeconds}s for agent '{agent}' pod"
            )
        finally:
            self._cold_waiters -= 1
            events = self._ready_events.get(channel)
            if events is not None:
                events.discard(ready)
                if not events:
                    self._ready_events.pop(channel, None)
            if demand_inc:
                with contextlib.suppress(Exception):
                    await self._decr_demand_script(keys=[demand_key])
            if rev_demand_inc:
                with contextlib.suppress(Exception):
                    await self._decr_demand_script(keys=[rev_demand_key])

    async def get_session_pod(self, session_id: str) -> ClaimedPod | None:
        raw = await self.redis.get(active_session_key(session_id))
        if not raw:
            return None
        meta = json.loads(raw)
        return ClaimedPod(
            pod_name=meta["podName"],
            namespace=meta["namespace"],
            agent_name=meta["agentName"],
            revision=meta["revision"],
            pod_ip=meta["podIp"],
            runner_port=int(meta.get("runnerPort", 8080)),
            claim_type="warm",
        )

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
        """Release session ownership and recycle the pod or return it to the warm pool.

        Returns ``False`` (and leaves the pod alone) when ``session_id`` no longer owns
        ``pod_name`` -- e.g. a delayed callback after Cooldown reuse handed it to another call.
        """
        released = await self._release_script(
            keys=[
                active_session_key(session_id),
                agent_active_set_key(namespace, agent),
                pod_owner_key(namespace, pod_name),
            ],
            args=[pod_name, session_id, namespace],
        )
        if not int(released or 0):
            logger.warning(
                "Ignoring release of pod %s/%s by session %s: no longer its owner",
                namespace,
                pod_name,
                session_id,
            )
            return False

        current_rev = await self.redis.get(agent_revision_key(namespace, agent))
        canary_rev = await self.redis.get(agent_canary_revision_key(namespace, agent))
        if (
            reuse_policy == ReusePolicy.COOLDOWN
            and revision
            and revision
            in (
                current_rev,
                canary_rev,
            )
        ):
            meta_raw = await self.redis.get(pod_meta_key(namespace, pod_name))
            warm_ok = False
            if meta_raw:
                # Patch K8s state to WARM *before* exposing the pod in Redis so a concurrent
                # claim on another replica can never have its ACTIVE label overwritten back to WARM.
                try:
                    warm_ok = await self.k8s.patch_pod_state(
                        pod_name=pod_name,
                        state=PodState.WARM,
                        namespace=namespace,
                        cooldown_until=time.time() + cooldown_seconds,
                    )
                except Exception as exc:
                    # Never re-expose a pod whose label still says ACTIVE: recycle it instead.
                    logger.warning(
                        "Could not mark pod %s/%s warm for reuse; recycling it: %s",
                        namespace,
                        pod_name,
                        exc,
                    )
            if warm_ok:
                await self._register_script(
                    keys=[
                        warm_pool_key(namespace, agent, revision),
                        pod_meta_key(namespace, pod_name),
                        pod_owner_key(namespace, pod_name),
                        agent_active_set_key(namespace, agent),
                    ],
                    args=[pod_name, meta_raw],
                )
                return True

        await self.redis.delete(pod_meta_key(namespace, pod_name))
        await self.k8s.patch_pod_state(
            pod_name=pod_name,
            state=PodState.TERMINATED,
            namespace=namespace,
        )
        return True
