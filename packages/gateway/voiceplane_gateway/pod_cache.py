"""Watch cache of operator-managed agent pods: the Gateway's view of the warm pool.

The pod labels are the pool's only record (docs/design/pool-state-in-kubernetes.md). This
module keeps an in-memory copy of every managed pod, fed by list+watch the way client-go
informers are: LIST, then WATCH from the list's resourceVersion with bookmarks; on 410 Gone
or a broken watch, LIST again and diff, so pods deleted during the gap are dropped too.
(kubernetes_asyncio's own watch only retries a 410 once with the same, still-expired
resourceVersion, so the re-list is done here.)

The Gateway may not read pods cluster-wide, so there is one such list+watch per namespace it
serves (the agents namespace and every ``voiceplane.io/tenant=true`` namespace), each with its
own resourceVersion; a namespace watch starts and stops them as organizations come and go.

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
    CRD_KIND,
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
    """Where the cache lists and watches managed pods (the API server, or a test fake).

    Namespace-scoped: the namespaces to watch come from :meth:`list_pod_namespaces` and
    :meth:`watch_pod_namespaces`, and each one is listed and watched on its own. A source
    that can also see every namespace in one stream (the in-memory test fake) may instead
    provide ``list_managed_pods()`` and ``watch_managed_pods(resource_version)``; the cache
    then runs a single list+watch over it.
    """

    async def list_pod_namespaces(self) -> tuple[list[str], str]:
        """Names of the namespaces to watch, plus the namespace list's resourceVersion."""
        ...

    def watch_pod_namespaces(self, resource_version: str) -> AsyncIterator[dict[str, Any]]:
        """Namespace watch events; ``DELETED`` means stop watching that namespace."""
        ...

    async def list_namespace_pods(self, namespace: str) -> tuple[list[dict[str, Any]], str]:
        """Managed pods of one namespace as raw (camelCase) dicts, plus the list's RV."""
        ...

    def watch_namespace_pods(
        self, namespace: str, resource_version: str
    ) -> AsyncIterator[dict[str, Any]]:
        """Watch events ``{"type": ..., "object": raw_pod}`` in ``namespace``.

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
    # uids of the pod's VoiceAgent ownerReferences (the Operator sets exactly one).
    owner_uids: frozenset[str] = frozenset()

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
            owner_uids=frozenset(
                str(ref.get("uid"))
                for ref in meta.get("ownerReferences") or []
                if isinstance(ref, dict) and ref.get("kind") == CRD_KIND and ref.get("uid")
            ),
        )

    @property
    def key(self) -> PodKey:
        return (self.namespace, self.name)

    def owned_by(self, agent_uid: str | None) -> bool:
        """Whether an ownerReference names the VoiceAgent ``agent_uid``.

        Labels are not ownership: anyone who can create pods in a tenant namespace can label
        one like an agent pod. Only the Operator's pods carry the agent's ownerReference by
        uid, the same check the Operator applies (``_is_owned_by``).
        """
        return bool(agent_uid) and agent_uid in self.owner_uids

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
        # Every cached pod carrying a session label, per session (normally exactly one).
        self._by_session: dict[str, set[PodKey]] = {}
        self._changed: dict[AgentKey, asyncio.Event] = {}
        self._synced = asyncio.Event()
        self._relist_backoff = relist_backoff_seconds
        self._max_backoff = max_backoff_seconds
        # Per-namespace list+watch tasks (namespace-scoped sources only).
        self._scopes: dict[str, asyncio.Task[None]] = {}
        self._scope_attempted: dict[str, asyncio.Event] = {}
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

    @property
    def namespaces(self) -> set[str]:
        """Namespaces watched one by one (empty for a single cluster-wide stream)."""
        return set(self._scopes)

    def get(self, namespace: str, name: str) -> CachedPod | None:
        return self._pods.get((namespace, name))

    def session_pods(self, session_id: str) -> list[CachedPod]:
        """Every cached pod labelled with ``session_id``, by name.

        Normally one. Two when a claim left a second pod labelled: an unusable pod whose
        rollback (``_abandon_claim``) failed, or a claim with an unknown outcome whose patch
        landed after the Gateway had read the pod back and moved on to another one.
        """
        keys = self._by_session.get(session_id) or ()
        found = [self._pods[k] for k in keys if k in self._pods]
        return sorted(
            (p for p in found if p.session_id == session_id), key=lambda p: (p.namespace, p.name)
        )

    def by_session(self, session_id: str) -> CachedPod | None:
        """The one cached pod labelled with ``session_id``; None if none or several.

        With several, neither the first nor the last labelled pod is reliably the session's
        (the failed rollback labels the unusable pod first, the late claim patch labels it
        last), so the cache does not guess: the caller asks the session record, which names
        the pod the call was set up on (:meth:`PoolManager.get_session_pod`).
        """
        pods = self.session_pods(session_id)
        return pods[0] if len(pods) == 1 else None

    def pods(self) -> Iterable[CachedPod]:
        return list(self._pods.values())

    def agent_pods(self, namespace: str, agent: str) -> list[CachedPod]:
        return [p for p in self._pods.values() if p.namespace == namespace and p.agent == agent]

    def warm_candidates(
        self, namespace: str, agent: str, revision: str, *, owner_uid: str | None
    ) -> list[CachedPod]:
        """Claimable pods of ``revision`` owned by the VoiceAgent ``owner_uid``, in random order.

        A look-alike pod (right labels, no ownerReference to the agent's uid) is never a
        candidate: claiming it would hand it the ``/activate`` payload (LiveKit token,
        callback token, SIP credentials). An unknown ``owner_uid`` matches nothing.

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
            and p.owned_by(owner_uid)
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

    def _unindex(self, session_id: str | None, key: PodKey) -> None:
        if not session_id:
            return
        keys = self._by_session.get(session_id)
        if keys is not None:
            keys.discard(key)
            if not keys:
                del self._by_session[session_id]

    def _store(self, pod: CachedPod) -> None:
        old = self._pods.get(pod.key)
        if old is not None and old.session_id != pod.session_id:
            self._unindex(old.session_id, pod.key)
        self._pods[pod.key] = pod
        if pod.session_id:
            self._by_session.setdefault(pod.session_id, set()).add(pod.key)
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

    def _forget(self, key: PodKey, *, report_lost: bool = True) -> None:
        old = self._pods.pop(key, None)
        if old is None:
            return
        self._unindex(old.session_id, key)
        self._notify(old.namespace, old.agent)
        if report_lost and old.holds_call and old.phase not in _TERMINAL_PHASES:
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

    def _replace_all(self, raw_pods: list[dict[str, Any]], namespace: str | None = None) -> None:
        """Swap in a fresh LIST, dropping pods that vanished while the watch was down.

        With ``namespace``, the LIST covered only that namespace: pods elsewhere are kept.
        """
        fresh: dict[PodKey, CachedPod] = {}
        for raw in raw_pods:
            pod = CachedPod.from_raw(raw)
            if pod.name and pod.namespace and namespace in (None, pod.namespace):
                fresh[pod.key] = pod
        scope = {k for k in self._pods if namespace in (None, k[0])}
        for key in scope - set(fresh):
            self._forget(key)
        for pod in fresh.values():
            current = self._pods.get(pod.key)
            if current is None or (
                current != pod and _rv_newer(pod.resource_version, current.resource_version)
            ):
                self._store(pod)

    def _apply_event(self, event: dict[str, Any], namespace: str | None = None) -> str | None:
        """Apply one watch event; returns the resourceVersion to resume from."""
        etype = str(event.get("type") or "").upper()
        obj = event.get("object") or {}
        meta = obj.get("metadata") or {}
        rv = meta.get("resourceVersion")
        if etype == "BOOKMARK":
            return str(rv) if rv else None
        pod_ns = str(meta.get("namespace") or "")
        if namespace is not None and pod_ns != namespace:
            return str(rv) if rv else None
        if etype == "DELETED":
            self._forget((pod_ns, str(meta.get("name") or "")))
        elif etype in ("ADDED", "MODIFIED"):
            self.observe(obj)
        return str(rv) if rv else None

    # ------------------------------------------------------------------- loop

    async def run(self) -> None:
        """List, then watch forever; re-list after a 410 or any watch failure."""
        if hasattr(self._source, "list_managed_pods"):
            await self._run_pods(None)
            return
        try:
            await self._run_namespaces()
        finally:
            for namespace in list(self._scopes):
                self._stop_scope(namespace)

    async def _run_pods(self, namespace: str | None) -> None:
        """List+watch the pods of one namespace (or of a cluster-wide test source) forever.

        Every namespace has its own resourceVersion: a watch resumes from the last version
        seen in that namespace, and a 410 re-lists only that namespace.
        """
        source: Any = self._source
        where = namespace or "all namespaces"
        backoff = self._relist_backoff
        while True:
            try:
                if namespace is None:
                    raw_pods, rv = await source.list_managed_pods()
                else:
                    raw_pods, rv = await source.list_namespace_pods(namespace)
                self._replace_all(raw_pods, namespace)
                if namespace is None:
                    self._synced.set()
                else:
                    self._mark_attempted(namespace)
                POD_CACHE_SIZE.set(len(self._pods))
                backoff = self._relist_backoff
                while True:
                    events = (
                        source.watch_managed_pods(rv)
                        if namespace is None
                        else source.watch_namespace_pods(namespace, rv)
                    )
                    async for event in events:
                        new_rv = self._apply_event(event, namespace)
                        if new_rv:
                            rv = new_rv
                    POD_CACHE_SIZE.set(len(self._pods))
                    # The server ended the watch (timeoutSeconds): resume from the last rv.
            except asyncio.CancelledError:
                raise
            except ApiException as exc:
                POD_CACHE_RELISTS.labels(reason="gone" if exc.status == 410 else "error").inc()
                if exc.status == 410:
                    logger.info("Pod watch in %s: resourceVersion expired; re-listing", where)
                    continue
                logger.warning(
                    "Pod watch in %s failed (HTTP %s); re-listing in %.1fs",
                    where,
                    exc.status,
                    backoff,
                )
            except Exception as exc:  # noqa: BLE001 - the cache must outlive any API hiccup
                POD_CACHE_RELISTS.labels(reason="error").inc()
                logger.warning(
                    "Pod watch in %s failed: %s; re-listing in %.1fs", where, exc, backoff
                )
            if namespace is not None:
                # A namespace the Gateway cannot read yet (a new tenant whose RoleBinding is
                # still being created) must not hold up the first sync of all the others.
                self._mark_attempted(namespace)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self._max_backoff)

    def _mark_attempted(self, namespace: str) -> None:
        event = self._scope_attempted.get(namespace)
        if event is not None:
            event.set()

    def _start_scope(self, namespace: str) -> None:
        task = self._scopes.get(namespace)
        if task is not None and not task.done():
            return
        self._scope_attempted.setdefault(namespace, asyncio.Event())
        self._scopes[namespace] = asyncio.create_task(
            self._run_pods(namespace), name=f"pod-watch-{namespace}"
        )

    def _stop_scope(self, namespace: str) -> None:
        """Stop watching ``namespace`` and drop its pods from the cache.

        The pods are dropped without ending their calls: a deleted namespace's pods were
        already reported by their own watch (the namespace stays Terminating until its pods
        are gone), and a namespace that merely lost its tenant label still runs its calls.
        """
        task = self._scopes.pop(namespace, None)
        self._scope_attempted.pop(namespace, None)
        if task is not None:
            task.cancel()
        for key in [k for k in self._pods if k[0] == namespace]:
            self._forget(key, report_lost=False)
        POD_CACHE_SIZE.set(len(self._pods))

    def _set_namespaces(self, names: Iterable[str]) -> None:
        wanted = set(names)
        for namespace in set(self._scopes) - wanted:
            self._stop_scope(namespace)
        for namespace in sorted(wanted):
            self._start_scope(namespace)

    async def _run_namespaces(self) -> None:
        """Follow the set of namespaces to watch, running one pod list+watch per namespace."""
        source: Any = self._source
        backoff = self._relist_backoff
        while True:
            try:
                names, rv = await source.list_pod_namespaces()
                self._set_namespaces(names)
                if not self._synced.is_set():
                    # Synced once every namespace known now has been listed (or has failed
                    # once): claims then see every warm pod that existed at startup.
                    await asyncio.gather(*(e.wait() for e in self._scope_attempted.values()))
                    self._synced.set()
                backoff = self._relist_backoff
                while True:
                    async for event in source.watch_pod_namespaces(rv):
                        etype = str(event.get("type") or "").upper()
                        meta = (event.get("object") or {}).get("metadata") or {}
                        name = str(meta.get("name") or "")
                        if etype in ("ADDED", "MODIFIED") and name:
                            self._start_scope(name)
                        elif etype == "DELETED" and name:
                            self._stop_scope(name)
                        if meta.get("resourceVersion"):
                            rv = str(meta["resourceVersion"])
            except asyncio.CancelledError:
                raise
            except ApiException as exc:
                POD_CACHE_RELISTS.labels(reason="gone" if exc.status == 410 else "error").inc()
                if exc.status == 410:
                    logger.info("Namespace watch resourceVersion expired; re-listing")
                    continue
                logger.warning(
                    "Namespace watch failed (HTTP %s); re-listing in %.1fs", exc.status, backoff
                )
            except Exception as exc:  # noqa: BLE001 - the cache must outlive any API hiccup
                POD_CACHE_RELISTS.labels(reason="error").inc()
                logger.warning("Namespace watch failed: %s; re-listing in %.1fs", exc, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, self._max_backoff)
