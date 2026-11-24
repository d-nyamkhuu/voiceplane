"""Redis coordination helper for warm-pool registration and cold-start demand wakeups."""

from __future__ import annotations

import json
import logging
from typing import Any

from pipecat_k8s_common.state import (
    agent_revision_key,
    demand_counter_key,
    pod_meta_key,
    pod_ready_channel,
    warm_pool_key,
)
from redis.asyncio import Redis

logger = logging.getLogger("pipecat_k8s_operator.redis")


class OperatorRedisSync:
    """Keeps Redis warm-pool indices synchronized with Kubernetes pod state."""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def set_current_revision(self, namespace: str, agent: str, revision: str) -> None:
        await self.redis.set(agent_revision_key(namespace, agent), revision)

    async def get_demand(self, namespace: str, agent: str) -> int:
        val = await self.redis.get(demand_counter_key(namespace, agent))
        try:
            return max(0, int(val)) if val is not None else 0
        except ValueError:
            return 0

    async def register_warm_pod(
        self,
        namespace: str,
        agent: str,
        revision: str,
        pod_name: str,
        pod_ip: str,
        runner_port: int,
        publish_ready: bool = False,
    ) -> None:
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
        pipe = self.redis.pipeline()
        pipe.set(pod_meta_key(namespace, pod_name), meta)
        pipe.sadd(warm_pool_key(namespace, agent, revision), pod_name)
        await pipe.execute()

        if publish_ready:
            await self.redis.publish(pod_ready_channel(namespace, agent), pod_name)

    async def remove_warm_pod(
        self, namespace: str, agent: str, revision: str, pod_name: str
    ) -> None:
        pipe = self.redis.pipeline()
        if revision:
            pipe.srem(warm_pool_key(namespace, agent, revision), pod_name)
        pipe.delete(pod_meta_key(namespace, pod_name))
        await pipe.execute()

    async def cleanup_agent(self, namespace: str, agent: str, revision: str) -> None:
        keys: list[Any] = [
            agent_revision_key(namespace, agent),
            demand_counter_key(namespace, agent),
        ]
        if revision:
            keys.append(warm_pool_key(namespace, agent, revision))
        await self.redis.delete(*keys)
