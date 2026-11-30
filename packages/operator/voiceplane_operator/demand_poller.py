"""Cold-start demand, polled from the Gateway replicas.

Each Gateway replica counts its own session starts that are waiting for a cold-start pod and
serves them at ``GET /internal/pool/demand``. The leader Operator polls every Gateway pod
(KEDA HTTP add-on's queue pinger pattern; Knative's activator similarly keeps demand out of
the API server). A replica that stops answering has its last answer dropped after a few
intervals, so a crashed Gateway's demand disappears with its requests.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

import aiohttp
from voiceplane_common.auth import pool_demand_key, sign_internal_request

logger = logging.getLogger("voiceplane_operator.demand")

DEMAND_PATH = "/internal/pool/demand"

DemandKey = tuple[str, str, str]  # (namespace, agent, revision)


def _ready(pod: Any) -> bool:
    status = getattr(pod, "status", None)
    if status is None or getattr(status, "phase", None) != "Running" or not status.pod_ip:
        return False
    if getattr(pod.metadata, "deletion_timestamp", None):
        return False
    return any(c.type == "Ready" and c.status == "True" for c in status.conditions or [])


class GatewayDemandPoller:
    """Aggregates cold-start waiters across Gateway replicas."""

    def __init__(
        self,
        core_v1: Any,
        *,
        namespace: str,
        label_selector: str,
        port: int,
        internal_auth_secret: str,
        interval_seconds: float = 1.0,
        request_timeout_seconds: float = 2.0,
        on_change: Callable[[str, str], None] | None = None,
        is_leader: Callable[[], bool] = lambda: True,
    ) -> None:
        self._core = core_v1
        self._namespace = namespace
        self._selector = label_selector
        self._port = port
        self._key = pool_demand_key(internal_auth_secret) if internal_auth_secret else ""
        self.interval = interval_seconds
        self._timeout = request_timeout_seconds
        self._on_change = on_change
        self._is_leader = is_leader
        self._stale_after = max(3 * interval_seconds, 3.0)
        # gateway pod name -> (monotonic time of last answer, its demand)
        self._by_gateway: dict[str, tuple[float, dict[DemandKey, int]]] = {}
        self._total: dict[DemandKey, int] = {}
        self._session: aiohttp.ClientSession | None = None
        self._inflight: asyncio.Task[None] | None = None

    # ------------------------------------------------------------- reads

    def demands(
        self, namespace: str, agent: str, revision: str, canary_revision: str | None
    ) -> tuple[int, int, int]:
        """(all demand for the agent, demand for ``revision``, demand for the canary)."""
        total = stable = canary = 0
        for (ns, ag, rev), n in self._total.items():
            if (ns, ag) != (namespace, agent):
                continue
            total += n
            if rev == revision:
                stable += n
            elif canary_revision and rev == canary_revision:
                canary += n
        return total, stable, canary

    # ----------------------------------------------------------- polling

    def _aggregate(self) -> dict[DemandKey, int]:
        now = time.monotonic()
        for name in [n for n, (ts, _) in self._by_gateway.items() if now - ts > self._stale_after]:
            self._by_gateway.pop(name, None)
        total: dict[DemandKey, int] = {}
        for _, demand in self._by_gateway.values():
            for key, n in demand.items():
                total[key] = total.get(key, 0) + n
        return total

    async def _poll_gateway(self, session: aiohttp.ClientSession, ip: str) -> dict[DemandKey, int]:
        headers = sign_internal_request(self._key, b"", method="GET", path=DEMAND_PATH)
        async with session.get(f"http://{ip}:{self._port}{DEMAND_PATH}", headers=headers) as resp:
            resp.raise_for_status()
            body = await resp.json()
        out: dict[DemandKey, int] = {}
        for item in body.get("demand") or []:
            try:
                key = (str(item["namespace"]), str(item["agent"]), str(item["revision"]))
                waiters = int(item["waiters"])
            except (KeyError, TypeError, ValueError):
                continue
            if waiters > 0:
                out[key] = out.get(key, 0) + waiters
        return out

    async def poll_once(self, session: aiohttp.ClientSession) -> None:
        pods = await self._core.list_namespaced_pod(
            namespace=self._namespace,
            label_selector=self._selector,
            _request_timeout=self._timeout * 2,
        )
        targets = [(p.metadata.name, p.status.pod_ip) for p in pods.items if _ready(p)]

        async def one(name: str, ip: str) -> None:
            try:
                demand = await self._poll_gateway(session, ip)
            except Exception as exc:  # noqa: BLE001 - one replica failing never stops the rest
                logger.debug("Demand poll of gateway %s failed: %s", name, exc)
                return
            self._by_gateway[name] = (time.monotonic(), demand)

        await asyncio.gather(*(one(name, ip) for name, ip in targets))
        before = self._total
        self._total = self._aggregate()
        if self._on_change is None:
            return
        changed = {
            (ns, ag) for (ns, ag, rev), n in self._total.items() if before.get((ns, ag, rev)) != n
        }
        changed |= {(ns, ag) for (ns, ag, rev) in before if (ns, ag, rev) not in self._total}
        for ns, ag in sorted(changed):
            self._on_change(ns, ag)

    async def refresh(self) -> None:
        """Poll now (single-flight: joins a poll already in progress).

        The Operator calls this before planning an agent that shows demand: a waiter that
        was just served may still be in the last snapshot, and planning on it would start
        a pod nobody is waiting for.
        """
        if self._session is None or not self._is_leader():
            return
        if self._inflight is None or self._inflight.done():
            self._inflight = asyncio.ensure_future(self.poll_once(self._session))
        await asyncio.shield(self._inflight)

    def reset(self) -> None:
        self._by_gateway.clear()
        self._total = {}

    async def run(self) -> None:
        if not self._key:
            logger.error("No internal auth secret: cold-start demand polling is disabled")
            return
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            self._session = session
            try:
                while True:
                    if self._is_leader():
                        try:
                            await self.refresh()
                        except Exception as exc:  # noqa: BLE001 - keep polling
                            logger.warning("Gateway demand poll failed: %s", exc)
                    else:
                        self.reset()
                    await asyncio.sleep(self.interval)
            finally:
                self._session = None
