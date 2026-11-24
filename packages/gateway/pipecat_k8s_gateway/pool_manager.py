"""Atomic Redis warm-pod claiming, cold-start wakeup waiting, and pod release."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
from dataclasses import dataclass
from typing import Any

from pipecat_k8s_common.constants import PodState, ReusePolicy
from pipecat_k8s_common.crd import PipecatAgentSpec, compute_revision
from pipecat_k8s_common.state import (
    CLAIM_WARM_POD_LUA,
    DEMAND_CHANNEL,
    RELEASE_POD_LUA,
    active_session_key,
    agent_active_set_key,
    agent_revision_key,
    demand_counter_key,
    pod_meta_key,
    pod_owner_key,
    pod_ready_channel,
    warm_pool_key,
)
from redis.asyncio import Redis

from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.metrics import POD_CLAIM_DURATION, REJECTED_429

logger = logging.getLogger("pipecat_k8s_gateway.pool")


class PoolSaturatedError(Exception):
    """Raised when active sessions have reached maxAgents (maps to HTTP 429)."""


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

    def __init__(self, redis: Redis, k8s: K8sControlPlane) -> None:
        self.redis = redis
        self.k8s = k8s
        self._claim_script = self.redis.register_script(CLAIM_WARM_POD_LUA)
        self._release_script = self.redis.register_script(RELEASE_POD_LUA)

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
            ],
        )
        status = res[0]
        if status == "OK":
            meta = json.loads(res[2])
            return "OK", meta
        return status, None

    async def claim_pod(
        self,
        namespace: str,
        agent: str,
        spec: PipecatAgentSpec,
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
        session_ttl = spec.session.maxDurationSeconds + 120

        # Fast path: claim from warm pool (<10ms)
        status, meta = await self._try_claim_once(
            namespace=namespace,
            agent=agent,
            revision=revision,
            session_id=session_id,
            max_agents=spec.scaling.maxAgents,
            session_ttl=session_ttl,
        )
        if status == "FULL":
            REJECTED_429.labels(agent=agent).inc()
            raise PoolSaturatedError(
                f"Agent '{agent}' reached maxAgents ({spec.scaling.maxAgents})"
            )

        if status == "OK" and meta is not None:
            POD_CLAIM_DURATION.labels(agent=agent, claim_type="warm").observe(
                time.perf_counter() - t0
            )
            await self.k8s.patch_pod_state(
                pod_name=meta["podName"],
                state=PodState.ACTIVE,
                namespace=namespace,
                session_id=session_id,
            )
            return ClaimedPod(
                pod_name=meta["podName"],
                namespace=namespace,
                agent_name=agent,
                revision=meta.get("revision", revision),
                pod_ip=meta["podIp"],
                runner_port=int(meta.get("runnerPort", spec.runnerPort)),
                claim_type="warm",
            )

        # Cold-start path: signal Operator and wait for a pod to become WARM
        logger.info(
            "No warm pods for %s/%s (rev=%s); triggering cold-start demand",
            namespace,
            agent,
            revision,
        )
        demand_key = demand_counter_key(namespace, agent)
        await self.redis.incr(demand_key)
        await self.redis.expire(demand_key, spec.scaling.coldStartTimeoutSeconds + 30)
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

        pubsub = self.redis.pubsub()
        channel = pod_ready_channel(namespace, agent)
        await pubsub.subscribe(channel)
        deadline = time.monotonic() + spec.scaling.coldStartTimeoutSeconds
        try:
            while time.monotonic() < deadline:
                # Re-check revision in case an update occurred during cold start (unless pinned)
                current_rev = (
                    target_revision
                    or await self.redis.get(agent_revision_key(namespace, agent))
                    or revision
                )
                status, meta = await self._try_claim_once(
                    namespace=namespace,
                    agent=agent,
                    revision=current_rev,
                    session_id=session_id,
                    max_agents=spec.scaling.maxAgents,
                    session_ttl=session_ttl,
                )
                if status == "FULL":
                    REJECTED_429.labels(agent=agent).inc()
                    raise PoolSaturatedError(
                        f"Agent '{agent}' reached maxAgents ({spec.scaling.maxAgents})"
                    )
                if status == "OK" and meta is not None:
                    POD_CLAIM_DURATION.labels(agent=agent, claim_type="cold").observe(
                        time.perf_counter() - t0
                    )
                    await self.k8s.patch_pod_state(
                        pod_name=meta["podName"],
                        state=PodState.ACTIVE,
                        namespace=namespace,
                        session_id=session_id,
                    )
                    return ClaimedPod(
                        pod_name=meta["podName"],
                        namespace=namespace,
                        agent_name=agent,
                        revision=meta.get("revision", current_rev),
                        pod_ip=meta["podIp"],
                        runner_port=int(meta.get("runnerPort", spec.runnerPort)),
                        claim_type="cold",
                    )

                remaining = max(0.05, min(0.5, deadline - time.monotonic()))
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        pubsub.get_message(ignore_subscribe_messages=True, timeout=remaining),
                        timeout=remaining + 0.1,
                    )

            raise ColdStartTimeoutError(
                f"Timed out waiting {spec.scaling.coldStartTimeoutSeconds}s for agent '{agent}' pod"
            )
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.aclose()
            new_val = await self.redis.decr(demand_key)
            if new_val < 0:
                await self.redis.set(demand_key, 0)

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
            args=[pod_name, session_id],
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
        if reuse_policy == ReusePolicy.COOLDOWN and current_rev == revision:
            meta_raw = await self.redis.get(pod_meta_key(namespace, pod_name))
            if meta_raw:
                await self.redis.sadd(warm_pool_key(namespace, agent, revision), pod_name)
                await self.k8s.patch_pod_state(
                    pod_name=pod_name,
                    state=PodState.WARM,
                    namespace=namespace,
                    cooldown_until=time.time() + cooldown_seconds,
                )
                return True

        await self.redis.delete(pod_meta_key(namespace, pod_name))
        await self.k8s.patch_pod_state(
            pod_name=pod_name,
            state=PodState.TERMINATED,
            namespace=namespace,
        )
        return True
