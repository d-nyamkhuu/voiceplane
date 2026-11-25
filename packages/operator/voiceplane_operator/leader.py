"""Kubernetes coordination.k8s.io/v1 Lease-based leader election for HA Operator replicas."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
from datetime import UTC, datetime, timedelta

from kubernetes_asyncio import client
from kubernetes_asyncio.client.exceptions import ApiException

logger = logging.getLogger("voiceplane_operator.leader")


class LeaseLeaderElector:
    """Active-standby leader election using a Kubernetes Lease object."""

    def __init__(
        self,
        namespace: str = "voiceplane-system",
        lease_name: str = "voiceplane-operator-leader",
        identity: str | None = None,
        lease_duration_seconds: int = 15,
        renew_interval_seconds: float = 5.0,
    ) -> None:
        self.namespace = namespace
        self.lease_name = lease_name
        self.identity = identity or os.getenv("POD_NAME") or socket.gethostname()
        self.lease_duration = lease_duration_seconds
        self.renew_interval = renew_interval_seconds
        self.is_leader: bool = False
        self._coord_api: client.CoordinationV1Api | None = None
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        self._coord_api = client.CoordinationV1Api()
        await self.try_acquire_or_renew()
        self._task = asyncio.create_task(self._loop(), name="lease-leader-election")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self.is_leader = False

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.renew_interval)
            try:
                await self.try_acquire_or_renew()
            except Exception:
                logger.warning("Leader election renew cycle failed", exc_info=True)
                self.is_leader = False

    async def try_acquire_or_renew(self) -> bool:
        assert self._coord_api is not None
        now = datetime.now(UTC)
        try:
            lease = await self._coord_api.read_namespaced_lease(
                name=self.lease_name, namespace=self.namespace
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
            body = client.V1Lease(
                metadata=client.V1ObjectMeta(name=self.lease_name, namespace=self.namespace),
                spec=client.V1LeaseSpec(
                    holder_identity=self.identity,
                    lease_duration_seconds=self.lease_duration,
                    acquire_time=now,
                    renew_time=now,
                ),
            )
            try:
                await self._coord_api.create_namespaced_lease(
                    namespace=self.namespace, body=body
                )
                self.is_leader = True
                logger.info("Acquired operator Lease %s/%s", self.namespace, self.lease_name)
                return True
            except ApiException as create_exc:
                if create_exc.status == 409:
                    self.is_leader = False
                    return False
                raise

        spec = lease.spec or client.V1LeaseSpec()
        holder = spec.holder_identity
        renew_time = spec.renew_time
        duration = spec.lease_duration_seconds or self.lease_duration
        expired = renew_time is None or (now - renew_time) > timedelta(seconds=duration)

        if holder == self.identity or expired:
            spec.holder_identity = self.identity
            spec.lease_duration_seconds = self.lease_duration
            if holder != self.identity:
                spec.acquire_time = now
            spec.renew_time = now
            lease.spec = spec
            try:
                await self._coord_api.replace_namespaced_lease(
                    name=self.lease_name, namespace=self.namespace, body=lease
                )
                if not self.is_leader:
                    logger.info("Became operator leader (%s)", self.identity)
                self.is_leader = True
                return True
            except ApiException as replace_exc:
                if replace_exc.status == 409:
                    self.is_leader = False
                    return False
                raise

        if self.is_leader:
            logger.warning("Lost operator leadership to %s", holder)
        self.is_leader = False
        return False
