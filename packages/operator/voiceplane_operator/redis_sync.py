"""Redis coordination helper for warm-pool registration and cold-start demand wakeups."""

from __future__ import annotations

import json
import logging
from typing import Any

from redis.asyncio import Redis
from voiceplane_common.state import (
    REGISTER_WARM_POD_LUA,
    agent_active_set_key,
    agent_canary_revision_key,
    agent_revision_key,
    demand_counter_key,
    pod_claimed_at_key,
    pod_meta_key,
    pod_owner_key,
    pod_ready_channel,
    revision_demand_counter_key,
    warm_pool_key,
)

logger = logging.getLogger("voiceplane_operator.redis")


class OperatorRedisSync:
    """Keeps Redis warm-pool indices synchronized with Kubernetes pod state."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def set_current_revision(self, namespace: str, agent: str, revision: str) -> None:
        await self.redis.set(agent_revision_key(namespace, agent), revision)

    async def set_canary_revision(
        self, namespace: str, agent: str, canary_revision: str | None
    ) -> None:
        key = agent_canary_revision_key(namespace, agent)
        if canary_revision:
            await self.redis.set(key, canary_revision)
        else:
            await self.redis.delete(key)

    async def get_demand(self, namespace: str, agent: str) -> int:
        val = await self.redis.get(demand_counter_key(namespace, agent))
        try:
            return max(0, int(val)) if val is not None else 0
        except ValueError:
            return 0

    async def get_revision_demand(self, namespace: str, agent: str, revision: str) -> int:
        if not revision:
            return 0
        val = await self.redis.get(revision_demand_counter_key(namespace, agent, revision))
        try:
            return max(0, int(val)) if val is not None else 0
        except ValueError:
            return 0

    async def is_pod_claimed(self, namespace: str, agent: str, pod_name: str) -> bool:
        pipe = self.redis.pipeline()
        pipe.exists(pod_owner_key(namespace, pod_name))
        pipe.sismember(agent_active_set_key(namespace, agent), pod_name)
        owner_exists, in_active = await pipe.execute()
        return bool(owner_exists or in_active)

    async def register_warm_pod(
        self,
        namespace: str,
        agent: str,
        revision: str,
        pod_name: str,
        pod_ip: str,
        runner_port: int,
        publish_ready: bool = False,
    ) -> bool:
        meta = json.dumps(
            {
                "podName": pod_name,
                "namespace": namespace,
                "agentName": agent,
                "revision": revision,
                "podIp": pod_ip,
                "runnerPort": runner_port,
            }
        )
        registered = await self.redis.eval(  # type: ignore[misc]
            REGISTER_WARM_POD_LUA,
            4,
            warm_pool_key(namespace, agent, revision),
            pod_meta_key(namespace, pod_name),
            pod_owner_key(namespace, pod_name),
            agent_active_set_key(namespace, agent),
            pod_name,
            meta,
        )
        if int(registered or 0) == 1:
            if publish_ready:
                await self.redis.publish(pod_ready_channel(namespace, agent), pod_name)
            return True
        return False

    async def remove_warm_pod(
        self, namespace: str, agent: str, revision: str, pod_name: str
    ) -> None:
        claimed = await self.is_pod_claimed(namespace, agent, pod_name)
        pipe = self.redis.pipeline()
        if revision:
            pipe.srem(warm_pool_key(namespace, agent, revision), pod_name)
        if not claimed:
            pipe.delete(pod_meta_key(namespace, pod_name))
        await pipe.execute()

    async def reconcile_active_set(
        self,
        namespace: str,
        agent: str,
        live_active_or_draining_pods: set[str],
        now: float,
        grace_seconds: float = 15.0,
    ) -> list[str]:
        active_key = agent_active_set_key(namespace, agent)
        members = await self.redis.smembers(active_key)  # type: ignore[misc]
        evicted: list[str] = []
        for raw_pod in sorted(members):
            pod_name = raw_pod.decode() if isinstance(raw_pod, bytes) else str(raw_pod)
            if pod_name in live_active_or_draining_pods:
                continue
            claimed_raw = await self.redis.get(pod_claimed_at_key(namespace, pod_name))
            if claimed_raw is not None:
                try:
                    if (now - float(claimed_raw)) < grace_seconds:
                        continue
                except ValueError:
                    pass
            pipe = self.redis.pipeline()
            pipe.srem(active_key, pod_name)
            pipe.delete(
                pod_owner_key(namespace, pod_name),
                pod_claimed_at_key(namespace, pod_name),
                pod_meta_key(namespace, pod_name),
            )
            await pipe.execute()
            evicted.append(pod_name)
        return evicted

    async def cleanup_agent(
        self,
        namespace: str,
        agent: str,
        revision: str,
        canary_revision: str | None = None,
    ) -> None:
        keys: list[Any] = [
            agent_revision_key(namespace, agent),
            agent_canary_revision_key(namespace, agent),
            agent_active_set_key(namespace, agent),
            demand_counter_key(namespace, agent),
        ]
        if revision:
            keys.append(warm_pool_key(namespace, agent, revision))
            keys.append(revision_demand_counter_key(namespace, agent, revision))
        if canary_revision:
            keys.append(warm_pool_key(namespace, agent, canary_revision))
            keys.append(revision_demand_counter_key(namespace, agent, canary_revision))
        await self.redis.delete(*keys)
