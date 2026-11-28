"""Redis coordination helper for warm-pool registration and cold-start demand wakeups."""

from __future__ import annotations

import json
import logging
from typing import Any

from redis.asyncio import Redis
from voiceplane_common.state import (
    REGISTER_WARM_POD_LUA,
    REMOVE_WARM_POD_LUA,
    active_session_key,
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


def hydrated_marker_key(namespace: str, agent: str) -> str:
    """Operator-private marker: this Redis already holds the agent's active-set state (POD-12).

    It has no TTL, so it is only missing on first sight of the agent or after Redis lost its
    data; only then is the active set rebuilt from the (possibly stale) pod LIST.
    """
    return f"voiceplane:operator:hydrated:{namespace}:{agent}"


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

    async def get_demands(
        self, namespace: str, agent: str, revision: str, canary_revision: str | None
    ) -> tuple[int, int, int]:
        """(agent demand, stable-revision demand, canary-revision demand) in one round trip."""
        pipe = self.redis.pipeline()
        pipe.get(demand_counter_key(namespace, agent))
        pipe.get(revision_demand_counter_key(namespace, agent, revision) if revision else "")
        if canary_revision:
            pipe.get(revision_demand_counter_key(namespace, agent, canary_revision))
        raw = await pipe.execute()

        def _num(val: Any) -> int:
            try:
                return max(0, int(val)) if val is not None else 0
            except ValueError:
                return 0

        demand = _num(raw[0])
        stable = _num(raw[1]) if revision else 0
        canary = _num(raw[2]) if canary_revision else 0
        return demand, stable, canary

    async def warm_pool_members(
        self, namespace: str, agent: str, revisions: set[str]
    ) -> dict[str, set[str]]:
        """Current warm-set members per revision (one SMEMBERS per revision, OPR-2)."""
        ordered = sorted(r for r in revisions if r)
        if not ordered:
            return {}
        pipe = self.redis.pipeline()
        for rev in ordered:
            pipe.smembers(warm_pool_key(namespace, agent, rev))
        results = await pipe.execute()
        return {
            rev: {m.decode() if isinstance(m, bytes) else str(m) for m in members or ()}
            for rev, members in zip(ordered, results, strict=True)
        }

    async def needs_active_rehydrate(self, namespace: str, agent: str) -> bool:
        return not await self.redis.exists(hydrated_marker_key(namespace, agent))

    async def mark_active_hydrated(self, namespace: str, agent: str) -> None:
        await self.redis.set(hydrated_marker_key(namespace, agent), "1")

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
        await self.redis.eval(  # type: ignore[misc]
            REMOVE_WARM_POD_LUA,
            4,
            warm_pool_key(namespace, agent, revision) if revision else "",
            pod_meta_key(namespace, pod_name),
            pod_owner_key(namespace, pod_name),
            agent_active_set_key(namespace, agent),
            pod_name,
        )

    async def reconcile_active_set(
        self,
        namespace: str,
        agent: str,
        live_active_or_draining_pods: set[str],
        now: float,
        grace_seconds: float = 15.0,
        live_pod_snapshots: list[Any] | None = None,
        session_ttl_seconds: int = 3720,
    ) -> list[str]:
        active_key = agent_active_set_key(namespace, agent)
        raw_members = await self.redis.smembers(active_key)  # type: ignore[misc]
        members = {
            m.decode() if isinstance(m, bytes) else str(m)
            for m in raw_members
        }

        # Self-heal Redis after an ephemeral Redis restart: re-hydrate active/draining K8s pods
        # back into agent_active_set_key, pod_owner_key, and active_session_key so maxAgents
        # caps and live session routing recover automatically.
        if live_pod_snapshots:
            for snap in live_pod_snapshots:
                if snap.name not in live_active_or_draining_pods:
                    continue
                if snap.name in members:
                    continue
                pipe = self.redis.pipeline()
                pipe.sadd(active_key, snap.name)
                if getattr(snap, "session_id", None):
                    pipe.set(
                        pod_owner_key(namespace, snap.name),
                        snap.session_id,
                        ex=session_ttl_seconds,
                        nx=True,
                    )
                    if getattr(snap, "pod_ip", None):
                        meta = json.dumps(
                            {
                                "podName": snap.name,
                                "namespace": namespace,
                                "agentName": agent,
                                "revision": getattr(snap, "revision", ""),
                                "podIp": snap.pod_ip,
                                "runnerPort": int(getattr(snap, "runner_port", 8080)),
                            }
                        )
                        pipe.set(pod_meta_key(namespace, snap.name), meta, nx=True)
                        pipe.set(
                            active_session_key(snap.session_id),
                            meta,
                            ex=session_ttl_seconds,
                            nx=True,
                        )
                await pipe.execute()

        evicted: list[str] = []
        for pod_name in sorted(members):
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
        set_keys: list[str] = [agent_active_set_key(namespace, agent)]
        if revision:
            set_keys.append(warm_pool_key(namespace, agent, revision))
        if canary_revision:
            set_keys.append(warm_pool_key(namespace, agent, canary_revision))

        pod_names: set[str] = set()
        for sk in set_keys:
            raw_members = await self.redis.smembers(sk)  # type: ignore[misc]
            for m in raw_members:
                pod_names.add(m.decode() if isinstance(m, bytes) else str(m))

        keys: list[Any] = [
            hydrated_marker_key(namespace, agent),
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
        for pod_name in pod_names:
            keys.append(pod_meta_key(namespace, pod_name))
            keys.append(pod_owner_key(namespace, pod_name))
            keys.append(pod_claimed_at_key(namespace, pod_name))
        await self.redis.delete(*keys)
