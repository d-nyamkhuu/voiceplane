"""Kubernetes coordination.k8s.io/v1 Lease-based leader election for HA Operator replicas."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import time
from collections.abc import Callable
from datetime import UTC, datetime

from kubernetes_asyncio import client
from kubernetes_asyncio.client.exceptions import ApiException

logger = logging.getLogger("voiceplane_operator.leader")

_LEASE_API_TIMEOUT_SECONDS = 5.0


class LeaseLeaderElector:
    """Active-standby leader election using a Kubernetes Lease object."""

    def __init__(
        self,
        namespace: str = "voiceplane-system",
        lease_name: str = "voiceplane-operator-leader",
        identity: str | None = None,
        lease_duration_seconds: int = 15,
        renew_interval_seconds: float = 5.0,
        on_change: Callable[[bool], None] | None = None,
    ) -> None:
        self.namespace = namespace
        self.lease_name = lease_name
        self.identity = identity or os.getenv("POD_NAME") or socket.gethostname()
        self.lease_duration = lease_duration_seconds
        self.lease_duration_seconds = lease_duration_seconds
        self.renew_interval = renew_interval_seconds
        self._is_leader: bool = False
        self._lease_expires_monotonic: float = 0.0
        self._observed_lease_key: tuple[str | None, datetime | None] | None = None
        self._observed_at_monotonic: float = 0.0
        self._coord_api: client.CoordinationV1Api | None = None
        self._task: asyncio.Task[None] | None = None
        # Called with the new state whenever leadership is gained or lost (as seen by the
        # renew loop); must not block.
        self._on_change = on_change
        self._reported_leader = False

    @property
    def is_leader(self) -> bool:
        return self._is_leader and time.monotonic() < self._lease_expires_monotonic

    @is_leader.setter
    def is_leader(self, value: bool) -> None:
        self._is_leader = bool(value)
        if value:
            self._lease_expires_monotonic = time.monotonic() + self.lease_duration_seconds
        else:
            self._lease_expires_monotonic = 0.0

    async def start(self) -> None:
        self._coord_api = client.CoordinationV1Api()
        try:
            await self.try_acquire_or_renew()
        except Exception:
            logger.warning("Initial leader election attempt failed", exc_info=True)
            self._is_leader = False
            self._lease_expires_monotonic = 0.0
        self._notify()
        self._task = asyncio.create_task(self._loop(), name="lease-leader-election")

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        if self._is_leader and self._coord_api is not None:
            # Voluntarily release the Lease on clean shutdown so a standby takes over immediately.
            with contextlib.suppress(Exception):
                lease = await asyncio.wait_for(
                    self._coord_api.read_namespaced_lease(
                        name=self.lease_name, namespace=self.namespace
                    ),
                    timeout=_LEASE_API_TIMEOUT_SECONDS,
                )
                if lease.spec and lease.spec.holder_identity == self.identity:
                    lease.spec.holder_identity = ""
                    lease.spec.lease_duration_seconds = 1
                    lease.spec.renew_time = datetime.now(UTC)
                    await asyncio.wait_for(
                        self._coord_api.replace_namespaced_lease(
                            name=self.lease_name, namespace=self.namespace, body=lease
                        ),
                        timeout=_LEASE_API_TIMEOUT_SECONDS,
                    )
        self._is_leader = False
        self._lease_expires_monotonic = 0.0
        self._reported_leader = False
        if self._coord_api is not None and hasattr(self._coord_api, "api_client"):
            with contextlib.suppress(Exception):
                await self._coord_api.api_client.close()

    def _notify(self) -> None:
        current = self.is_leader
        if current != self._reported_leader:
            self._reported_leader = current
            if self._on_change is not None:
                try:
                    self._on_change(current)
                except Exception:
                    logger.exception("Leadership change callback failed")

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.renew_interval)
            try:
                await self.try_acquire_or_renew()
            except Exception:
                # Keep leadership until _lease_expires_monotonic elapses so a single transient
                # API hiccup does not cause unnecessary leadership flapping.
                if time.monotonic() >= self._lease_expires_monotonic:
                    self._is_leader = False
                    self._lease_expires_monotonic = 0.0
                logger.warning("Leader election renew cycle failed", exc_info=True)
            self._notify()

    async def try_acquire_or_renew(self) -> bool:
        assert self._coord_api is not None
        t_before_rpc = time.monotonic()
        now = datetime.now(UTC)
        try:
            lease = await asyncio.wait_for(
                self._coord_api.read_namespaced_lease(
                    name=self.lease_name, namespace=self.namespace
                ),
                timeout=_LEASE_API_TIMEOUT_SECONDS,
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
            was_leader = self.is_leader
            body = client.V1Lease(
                metadata=client.V1ObjectMeta(name=self.lease_name, namespace=self.namespace),
                spec=client.V1LeaseSpec(
                    holder_identity=self.identity,
                    lease_duration_seconds=self.lease_duration_seconds,
                    acquire_time=now,
                    renew_time=now,
                ),
            )
            try:
                await asyncio.wait_for(
                    self._coord_api.create_namespaced_lease(namespace=self.namespace, body=body),
                    timeout=_LEASE_API_TIMEOUT_SECONDS,
                )
                self._is_leader = True
                self._lease_expires_monotonic = t_before_rpc + self.lease_duration_seconds
                if not was_leader:
                    # L-10: ensure _notify() fires on_change(True) after a local lease lapse.
                    self._reported_leader = False
                logger.info("Acquired operator Lease %s/%s", self.namespace, self.lease_name)
                return True
            except ApiException as create_exc:
                if create_exc.status == 409:
                    self._is_leader = False
                    self._lease_expires_monotonic = 0.0
                    return False
                raise

        t_after_read = time.monotonic()
        spec = lease.spec or client.V1LeaseSpec()
        holder = spec.holder_identity
        renew_time = spec.renew_time
        duration = spec.lease_duration_seconds or self.lease_duration_seconds

        # RES-6 / L-11: expiry is judged only by local monotonic time since this replica last saw
        # the lease change (like client-go). Record the observation timestamp AFTER the read
        # returns so slow RPC latency cannot shave time off the standby wait, and compare against
        # t_before_rpc (the earliest instant the latest read could reflect).
        lease_key = (holder, renew_time)
        if lease_key != self._observed_lease_key:
            self._observed_lease_key = lease_key
            self._observed_at_monotonic = t_after_read

        monotonic_expired = (t_before_rpc - self._observed_at_monotonic) > duration
        expired = not holder or monotonic_expired

        if holder == self.identity or expired:
            was_leader = self.is_leader
            spec.holder_identity = self.identity
            spec.lease_duration_seconds = self.lease_duration_seconds
            if holder != self.identity:
                spec.acquire_time = now
            spec.renew_time = now
            lease.spec = spec
            try:
                await asyncio.wait_for(
                    self._coord_api.replace_namespaced_lease(
                        name=self.lease_name, namespace=self.namespace, body=lease
                    ),
                    timeout=_LEASE_API_TIMEOUT_SECONDS,
                )
                self._is_leader = True
                self._lease_expires_monotonic = t_before_rpc + self.lease_duration_seconds
                self._observed_lease_key = (self.identity, now)
                self._observed_at_monotonic = time.monotonic()
                if not was_leader:
                    # L-10: if leadership lapsed locally while _reported_leader stayed True,
                    # reset _reported_leader so _notify() triggers the catch-up reconcile pass.
                    self._reported_leader = False
                    logger.info("Became operator leader (%s)", self.identity)
                return True
            except ApiException as replace_exc:
                if replace_exc.status == 409:
                    self._is_leader = False
                    self._lease_expires_monotonic = 0.0
                    return False
                raise

        if self.is_leader:
            logger.warning("Lost operator leadership to %s", holder)
        self._is_leader = False
        self._lease_expires_monotonic = 0.0
        return False
