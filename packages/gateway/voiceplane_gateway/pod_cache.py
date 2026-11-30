"""Watch cache of operator-managed agent pods: the Gateway's view of the warm pool.

The pod labels are the pool's only record (docs/design/pool-state-in-kubernetes.md). This
module keeps an in-memory copy of every managed pod, fed by list+watch the way client-go
informers are: LIST, then WATCH from the list's resourceVersion with bookmarks; on 410 Gone
or a broken watch, LIST again and diff, so pods deleted during the gap are dropped too.
(kubernetes_asyncio's own watch only retries a 410 once with the same, still-expired
resourceVersion, so the re-list is done here.)

Reads (warm candidates, session lookups, occupancy) are local. Writes go to the API server
as conditional patches; their responses are fed back with :meth:`PodCache.observe` so this
replica never picks a pod it has just claimed (kube-scheduler's "assume").

``on_call_pod_lost`` is the informer's event handler: it fires when a pod still holding a
call (ACTIVE or DRAINING with a session label) is deleted or exits, so the session can end
now instead of at the reaper's next level-triggered pass.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_common.constants import (
    ANNOTATION_COOLDOWN_UNTIL,
    ANNOTATION_POD_PORT,
    ANNOTATION_SESSION_STARTED_AT,
    DEFAULT_RUNNER_PORT,
    LABEL_AGENT,
    LABEL_REVISION,
    LABEL_SESSION_ID,
    LABEL_STATE,
    PodState,
)

from voiceplane_gateway.metrics import POD_CACHE_RELISTS, POD_CACHE_SIZE

logger = logging.getLogger("voiceplane_gateway.pod_cache")

PodKey = tuple[str, str]  # (namespace, name)
AgentKey = tuple[str, str]  # (namespace, agent)

_TERMINAL_PHASES = frozenset({"Succeeded", "Failed"})


class PodSource(Protocol):
    """Where the cache lists and watches managed pods (the API server, or a test fake)."""

    async def list_managed_pods(self) -> tuple[list[dict[str, Any]], str]:
        """All managed pods as raw (camelCase) dicts, plus the list's resourceVersion."""
        ...

    def watch_managed_pods(self, resource_version: str) -> AsyncIterator[dict[str, Any]]:
        """Watch events ``{"type": ..., "object": raw_pod}`` from ``resource_version``.

        Raises ``ApiException(410)`` when the version is too old; ends when the server
        closes the watch.
        """
        ...


@dataclass(frozen=True)
class CachedPod:
    """Immutable view of one managed pod, parsed from its raw API representation."""

    name: str
    namespace: str
    uid: str
    resource_version: str
    agent: str
    revision: str
    state: str
    session_id: str | None
    phase: str
    ready: bool
    pod_ip: str | None
    runner_port: int
    deleting: bool
    cooldown_until: float | None
    session_started_at: float | None = None

    @classmethod
    def from_raw(cls, pod: dict[str, Any]) -> CachedPod:
        meta = pod.get("metadata") or {}
        labels = meta.get("labels") or {}
        annotations = meta.get("annotations") or {}
        status = pod.get("status") or {}
        ready = any(
            c.get("type") == "Ready" and c.get("status") == "True"
            for c in status.get("conditions") or []
        )
        try:
            port = int(annotations.get(ANNOTATION_POD_PORT, DEFAULT_RUNNER_PORT))
        except (TypeError, ValueError):
            port = DEFAULT_RUNNER_PORT

        def _ts(key: str) -> float | None:
            with contextlib.suppress(TypeError, ValueError):
                raw_ts = annotations.get(key)
                return float(raw_ts) if raw_ts else None
            return None

        return cls(
            name=str(meta.get("name") or ""),
            namespace=str(meta.get("namespace") or ""),
            uid=str(meta.get("uid") or ""),
            resource_version=str(meta.get("resourceVersion") or ""),
            agent=str(labels.get(LABEL_AGENT) or ""),
            revision=str(labels.get(LABEL_REVISION) or ""),
            state=str(labels.get(LABEL_STATE) or PodState.PENDING.value),
            session_id=labels.get(LABEL_SESSION_ID) or None,
            phase=str(status.get("phase") or "Pending"),
            ready=ready,
            pod_ip=status.get("podIP") or None,
            runner_port=port,
            deleting=bool(meta.get("deletionTimestamp")),
            cooldown_until=_ts(ANNOTATION_COOLDOWN_UNTIL),
            session_started_at=_ts(ANNOTATION_SESSION_STARTED_AT),
        )

    @property
    def key(self) -> PodKey:
        return (self.namespace, self.name)

    @property
    def claimable(self) -> bool:
        """WARM, Ready, addressable and not being deleted."""
        return (
            self.state == PodState.WARM.value
            and self.ready
            and bool(self.pod_ip)
            and not self.deleting
            and self.phase == "Running"
        )

    @property
    def holds_call(self) -> bool:
        """Labelled as serving a session (ACTIVE or DRAINING with a session id)."""
        return bool(self.session_id) and self.state in (
            PodState.ACTIVE.value,
            PodState.DRAINING.value,
        )

    @property
    def occupies_slot(self) -> bool:
        """Counts against ``maxAgents`` exactly like the operator planner's ``occupied``.

        ACTIVE and DRAINING pods that have not exited, including ones already being
        deleted (a terminating pod may still carry a live call).
        """
        return (
            self.state in (PodState.ACTIVE.value, PodState.DRAINING.value)
            and self.phase not in _TERMINAL_PHASES
        )


def _rv_newer(candidate: str, current: str) -> bool:
    """Whether ``candidate`` is at least as new as ``current``.

    resourceVersions are opaque, but on every supported API server they are integers
    (guaranteed comparable since Kubernetes 1.35, KEP-5504). If either is not numeric the
    candidate wins, which is what an informer without comparison would do.
    """
    if candidate.isdigit() and current.isdigit():
        return int(candidate) >= int(current)
    return True


class PodCache:
    """In-memory, watch-fed index of managed pods with change notifications per agent."""

    def __init__(
        self,
        source: PodSource,
        *,
        relist_backoff_seconds: float = 1.0,
        max_backoff_seconds: float = 30.0,
    ) -> None:
        self._source = source
        self._pods: dict[PodKey, CachedPod] = {}
        self._by_session: dict[str, PodKey] = {}
        self._changed: dict[AgentKey, asyncio.Event] = {}
        self._synced = asyncio.Event()
        self._relist_backoff = relist_backoff_seconds
        self._max_backoff = max_backoff_seconds
        # Called with (pod, "deleted" | "failed" | "succeeded"); must not block.
        self.on_call_pod_lost: Callable[[CachedPod, str], None] | None = None

    # ------------------------------------------------------------------ reads

    @property
    def synced(self) -> bool:
        return self._synced.is_set()

    async def wait_synced(self, timeout: float) -> bool:
        if self._synced.is_set():
            return True
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._synced.wait(), timeout=timeout)
        return self._synced.is_set()

    def get(self, namespace: str, name: str) -> CachedPod | None:
        return self._pods.get((namespace, name))

    def by_session(self, session_id: str) -> CachedPod | None:
        key = self._by_session.get(session_id)
        pod = self._pods.get(key) if key else None
        return pod if pod is not None and pod.session_id == session_id else None

    def pods(self) -> Iterable[CachedPod]:
        return list(self._pods.values())

    def agent_pods(self, namespace: str, agent: str) -> list[CachedPod]:
        return [p for p in self._pods.values() if p.namespace == namespace and p.agent == agent]

    def warm_candidates(self, namespace: str, agent: str, revision: str) -> list[CachedPod]:
        """Claimable pods of ``revision`` in random order.

        Random order spreads concurrent claims from several Gateway replicas over different
        pods, so they rarely race for the same one (Agones #4190).
        """
        found = [
            p
            for p in self._pods.values()
            if p.namespace == namespace
            and p.agent == agent
            and p.revision == revision
            and p.claimable
        ]
        rng = secrets.SystemRandom()
        rng.shuffle(found)
        return found

    def occupied(self, namespace: str, agent: str) -> int:
        return sum(1 for p in self.agent_pods(namespace, agent) if p.occupies_slot)

    def change_event(self, namespace: str, agent: str) -> asyncio.Event:
        """An event set on the next change to any pod of the agent.

        Take it *before* checking the cache, then wait on it: a change in between still
        wakes the waiter (KEDA's re-check-after-subscribe).
        """
        key = (namespace, agent)
        event = self._changed.get(key)
        if event is None or event.is_set():
            event = asyncio.Event()
            self._changed[key] = event
        return event

    # ----------------------------------------------------------------- writes

    def observe(self, raw_pod: dict[str, Any]) -> CachedPod | None:
        """Record a pod as returned by this replica's own write (or a watch event)."""
        pod = CachedPod.from_raw(raw_pod)
        if not pod.name or not pod.namespace:
            return None
        current = self._pods.get(pod.key)
        if current is not None and not _rv_newer(pod.resource_version, current.resource_version):
            return current
        self._store(pod)
        return pod

    def _store(self, pod: CachedPod) -> None:
        old = self._pods.get(pod.key)
        if (
            old is not None
            and old.session_id
            and old.session_id != pod.session_id
            and self._by_session.get(old.session_id) == pod.key
        ):
            self._by_session.pop(old.session_id, None)
        self._pods[pod.key] = pod
        if pod.session_id:
            self._by_session[pod.session_id] = pod.key
        self._notify(pod.namespace, pod.agent)
        if old is not None and old.agent != pod.agent:
            self._notify(old.namespace, old.agent)
        if (
            old is not None
            and old.holds_call
            and old.phase not in _TERMINAL_PHASES
            and pod.phase in _TERMINAL_PHASES
            and pod.session_id == old.session_id
        ):
            self._call_pod_lost(pod, pod.phase.lower())

    def _forget(self, key: PodKey) -> None:
        old = self._pods.pop(key, None)
        if old is None:
            return
        if old.session_id and self._by_session.get(old.session_id) == key:
            self._by_session.pop(old.session_id, None)
        self._notify(old.namespace, old.agent)
        if old.holds_call and old.phase not in _TERMINAL_PHASES:
            self._call_pod_lost(old, "deleted")

    def _call_pod_lost(self, pod: CachedPod, reason: str) -> None:
        if self.on_call_pod_lost is None:
            return
        try:
            self.on_call_pod_lost(pod, reason)
        except Exception:  # noqa: BLE001 - a handler bug must never stop the watch
            logger.warning("Pod-lost handler failed for %s/%s", *pod.key, exc_info=True)

    def _notify(self, namespace: str, agent: str) -> None:
        event = self._changed.pop((namespace, agent), None)
        if event is not None:
            event.set()

    def _replace_all(self, raw_pods: list[dict[str, Any]]) -> None:
        """Swap in a fresh LIST, dropping pods that vanished while the watch was down."""
        fresh: dict[PodKey, CachedPod] = {}
        for raw in raw_pods:
            pod = CachedPod.from_raw(raw)
            if pod.name and pod.namespace:
                fresh[pod.key] = pod
        for key in set(self._pods) - set(fresh):
            self._forget(key)
        for pod in fresh.values():
            current = self._pods.get(pod.key)
            if current is None or (
                current != pod and _rv_newer(pod.resource_version, current.resource_version)
            ):
                self._store(pod)

    def _apply_event(self, event: dict[str, Any]) -> str | None:
        """Apply one watch event; returns the resourceVersion to resume from."""
        etype = str(event.get("type") or "").upper()
        obj = event.get("object") or {}
        meta = obj.get("metadata") or {}
        rv = meta.get("resourceVersion")
        if etype == "BOOKMARK":
            return str(rv) if rv else None
        if etype == "DELETED":
            self._forget((str(meta.get("namespace") or ""), str(meta.get("name") or "")))
        elif etype in ("ADDED", "MODIFIED"):
            self.observe(obj)
        return str(rv) if rv else None

    # ------------------------------------------------------------------- loop

    async def run(self) -> None:
        """List, then watch forever; re-list after a 410 or any watch failure."""
        backoff = self._relist_backoff
        while True:
            try:
                raw_pods, rv = await self._source.list_managed_pods()
                self._replace_all(raw_pods)
                self._synced.set()
                POD_CACHE_SIZE.set(len(self._pods))
                backoff = self._relist_backoff
                while True:
                    async for event in self._source.watch_managed_pods(rv):
                        new_rv = self._apply_event(event)
                        if new_rv:
                            rv = new_rv
                    POD_CACHE_SIZE.set(len(self._pods))
                    # The server ended the watch (timeoutSeconds): resume from the last rv.
            except asyncio.CancelledError:
                raise
            except ApiException as exc:
                POD_CACHE_RELISTS.labels(reason="gone" if exc.status == 410 else "error").inc()
                if exc.status == 410:
                    logger.info("Pod watch resourceVersion expired; re-listing")
                    continue
                logger.warning(
                    "Pod watch failed (HTTP %s); re-listing in %.1fs", exc.status, backoff
                )
            except Exception as exc:  # noqa: BLE001 - the cache must outlive any API hiccup
                POD_CACHE_RELISTS.labels(reason="error").inc()
                logger.warning("Pod watch failed: %s; re-listing in %.1fs", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self._max_backoff)
