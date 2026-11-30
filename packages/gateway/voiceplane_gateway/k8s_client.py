"""Kubernetes API wrapper for managing VoiceAgent CRDs, Pods, Secrets, and Log Streams."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import TYPE_CHECKING, Any

from kubernetes_asyncio import client, config, watch
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_common import constants
from voiceplane_common.constants import (
    AGENT_ACTIVE_PDB_NAME,
    AGENT_NETWORK_POLICY_NAME,
    CRD_API_VERSION,
    CRD_GROUP,
    CRD_KIND,
    CRD_PLURAL,
    CRD_VERSION,
    DEFAULT_AGENTS_NAMESPACE,
    LABEL_AGENT,
    LABEL_MANAGED_BY,
    LABEL_REVISION,
    LABEL_SECRET_TYPE,
    LABEL_SESSION_ID,
    LABEL_STATE,
    LABEL_TENANT_NAMESPACE,
    MANAGED_BY_VALUE,
    PodState,
)
from voiceplane_common.crd import PoolCounts, VoiceAgentSpec, compute_revision
from voiceplane_common.k8s import ignore_404
from voiceplane_common.models import AgentResponse, PodSummary, SecretSetSummary
from voiceplane_common.podstate import is_test_failure

if TYPE_CHECKING:
    from voiceplane_gateway.context import GatewayContext

logger = logging.getLogger("voiceplane_gateway.k8s")

_CONFLICT_ATTEMPTS = 5
_NAMESPACE_FANOUT_LIMIT = 16


class AgentSpecConflictError(Exception):
    """A whole-spec write lost to a concurrent spec change (HTTP 409 for the caller)."""


class SecretRollError(Exception):
    """Some agents could not be rolled after a secret change; the secret itself was written."""

    def __init__(self, rolled: list[str], failed: dict[str, str]) -> None:
        self.rolled = rolled
        self.failed = failed
        names = ", ".join(sorted(failed))
        super().__init__(f"Secret updated, but rolling {len(failed)} agent(s) failed: {names}")


class _TimeoutApiClient(client.ApiClient):
    """ApiClient that applies a default ``_request_timeout`` to every call.

    kubernetes_asyncio sends no timeout at all by default, so a half-open connection to the
    API server would hang session start, the reaper and every background loop.
    """

    def __init__(self, *args: Any, default_timeout: float = 30.0, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._default_timeout = default_timeout

    def call_api(self, *args: Any, **kwargs: Any) -> Any:  # type: ignore[override]
        # Generated API methods pass _request_timeout by keyword (None when unset).
        if kwargs.get("_request_timeout") is None:
            kwargs["_request_timeout"] = self._default_timeout
        return super().call_api(*args, **kwargs)


class AgentNotFoundError(LookupError):
    """A field-scoped VoiceAgent update targeted an agent that doesn't exist."""


class PodPatchRejected(Exception):
    """A pod JSON Patch was rejected with 422.

    ``lost_race`` is the server message's hint that a ``test`` op no longer held. It is only
    a hint (the text is not an API contract): callers decide by re-reading the pod.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.lost_race = is_test_failure(422, message)


def _api_error_message(exc: ApiException) -> str:
    """The API server's Status message plus its ``details.causes`` messages.

    For a rejected JSON Patch the top-level message is generic ("the server rejected our
    request due to an error in our request"); the json-patch error text is in the causes.
    """
    body = getattr(exc, "body", None)
    if body:
        with contextlib.suppress(ValueError, TypeError):
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                parts = [str(parsed.get("message") or "")]
                causes = (parsed.get("details") or {}).get("causes") or []
                parts += [str(c.get("message") or "") for c in causes if isinstance(c, dict)]
                text = "; ".join(p for p in parts if p)
                if text:
                    return text
        return str(body)
    return str(getattr(exc, "reason", "") or exc)


async def _read_json_response(resp: Any) -> Any:
    """Body of a ``_preload_content=False`` response, raising ApiException on non-2xx.

    kubernetes_asyncio only raises for error statuses when it preloads the content itself,
    so a raw response must be checked here: a 403 or 422 must never be parsed as a pod.
    """
    try:
        body = await resp.read()
    finally:
        resp.release()
    status = int(getattr(resp, "status", 200) or 200)
    if not 200 <= status <= 299:
        exc = ApiException(status=status, reason=str(getattr(resp, "reason", "") or ""))
        exc.body = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
        raise exc
    return json.loads(body)


async def _retry_on_conflict(what: str, write: Callable[[], Awaitable[Any]]) -> Any:
    """Run an idempotent read-then-replace ``write``, retrying a lost resourceVersion race.

    Kubernetes controllers keep rewriting status on the objects the gateway replaces (the
    operator updates VoiceAgent status, the quota/disruption controllers ResourceQuota/PDB
    status) whenever pods come and go, so with a busy warm pool a replace can lose to a
    status write with 409. Each attempt re-reads, so a retry applies the caller's change on
    top of the latest version. Other errors, and a conflict that persists, propagate.
    """
    for attempt in range(1, _CONFLICT_ATTEMPTS + 1):
        try:
            return await write()
        except ApiException as exc:
            if exc.status != 409 or attempt == _CONFLICT_ATTEMPTS:
                raise
            logger.info(
                "%s conflicted (attempt %d/%d); retrying", what, attempt, _CONFLICT_ATTEMPTS
            )
            await asyncio.sleep(0.05 * attempt)
    raise AssertionError("unreachable")


def _crd(namespace: str, **kwargs: Any) -> dict[str, Any]:
    """Keyword arguments addressing VoiceAgent objects in ``namespace``."""
    return {
        "group": CRD_GROUP,
        "version": CRD_VERSION,
        "namespace": namespace,
        "plural": CRD_PLURAL,
        **kwargs,
    }


def _secret_summary(
    secret: Any,
    *,
    default_type: str = "Opaque",
    keys: list[str] | None = None,
    with_created: bool = False,
    **extra: Any,
) -> SecretSetSummary:
    meta = secret.metadata
    if with_created:
        created = meta.creation_timestamp
        extra["createdAt"] = created.isoformat() if created else None
    return SecretSetSummary(
        name=meta.name,
        namespace=meta.namespace or "",
        type=secret.type or default_type,
        keys=sorted((secret.data or {}).keys()) if keys is None else keys,
        **extra,
    )


class NamespaceTerminatingError(Exception):
    """The namespace is still being deleted (a just-removed organization's), so it cannot be
    registered again until Kubernetes has finished removing it."""


class K8sControlPlane:
    """Async Kubernetes control-plane client for VoiceAgent CRDs, Pods, and Secrets."""

    def __init__(
        self,
        default_namespace: str = DEFAULT_AGENTS_NAMESPACE,
        request_timeout: float = 30.0,
    ) -> None:
        self.default_namespace = default_namespace
        self.request_timeout = request_timeout
        self._core: client.CoreV1Api | None = None
        self._custom: client.CustomObjectsApi | None = None
        self._networking: client.NetworkingV1Api | None = None
        self._policy: client.PolicyV1Api | None = None
        self._rbac: client.RbacAuthorizationV1Api | None = None
        self._api_client: client.ApiClient | None = None
        # Long-running pod/namespace watches only (see _watch_core_api).
        self._watch_api_client: client.ApiClient | None = None
        self._watch_core: client.CoreV1Api | None = None
        self.agent_cache_ttl = 2.0
        self._agent_cache: dict[tuple[str, str], tuple[float, AgentResponse]] = {}
        self._agent_uids: dict[tuple[str, str], tuple[float, str]] = {}
        self.connected: bool = False

    async def connect(self) -> None:
        try:
            config.load_incluster_config()
        except config.ConfigException:
            try:
                await config.load_kube_config()
            except Exception:
                logger.warning("No Kubernetes config found; K8s API operations disabled")
                return
        self._api_client = _TimeoutApiClient(default_timeout=self.request_timeout)
        self._core = client.CoreV1Api(self._api_client)
        self._custom = client.CustomObjectsApi(self._api_client)
        self._networking = client.NetworkingV1Api(self._api_client)
        self._policy = client.PolicyV1Api(self._api_client)
        self._rbac = client.RbacAuthorizationV1Api(self._api_client)
        watch_config = client.Configuration.get_default_copy()
        watch_config.connection_pool_maxsize = 0  # aiohttp: no limit (one per open watch)
        self._watch_api_client = client.ApiClient(configuration=watch_config)
        self._watch_core = client.CoreV1Api(self._watch_api_client)
        self.connected = True

    async def close(self) -> None:
        if self._api_client is not None:
            await self._api_client.close()
        if self._watch_api_client is not None:
            await self._watch_api_client.close()

    def _require_connected(self) -> tuple[client.CoreV1Api, client.CustomObjectsApi]:
        if not self.connected or self._core is None or self._custom is None:
            raise RuntimeError("Kubernetes client is not connected")
        return self._core, self._custom

    # ---------- Agents (VoiceAgent CRD) ----------

    def _crd_to_agent_response(self, obj: dict[str, Any]) -> AgentResponse:
        meta = obj.get("metadata", {})
        spec = VoiceAgentSpec.model_validate(obj.get("spec", {}))
        status = obj.get("status") or {}
        counts = PoolCounts.model_validate(status.get("counts") or {})
        return AgentResponse(
            name=meta["name"],
            namespace=meta.get("namespace", self.default_namespace),
            revision=status.get("currentRevision") or compute_revision(spec),
            canaryRevision=status.get("canaryRevision"),
            phase=status.get("phase") or "Pending",
            statusMessage=status.get("message"),
            spec=spec,
            counts=counts,
            createdAt=meta.get("creationTimestamp"),
            generation=meta.get("generation"),
        )

    async def list_agents(self, namespace: str | None = None) -> list[AgentResponse]:
        _, custom = self._require_connected()
        ns = namespace or self.default_namespace
        if ns == "*":
            res = await custom.list_cluster_custom_object(
                group=CRD_GROUP, version=CRD_VERSION, plural=CRD_PLURAL
            )
        else:
            res = await custom.list_namespaced_custom_object(**_crd(ns))
        agents: list[AgentResponse] = []
        for item in res.get("items", []):
            try:
                agents.append(self._crd_to_agent_response(item))
            except Exception as exc:
                bad_name = (item.get("metadata") or {}).get("name", "<unknown>")
                logger.warning("Skipping malformed VoiceAgent CRD '%s': %s", bad_name, exc)
        return agents

    async def get_agent_cached(
        self, name: str, namespace: str | None = None
    ) -> AgentResponse | None:
        """``get_agent`` through a short per-replica cache, for call-setup hot paths.

        Every call start used to GET the VoiceAgent from the API server. Specs change rarely
        and this replica's own writes invalidate the entry; another replica's write is seen
        within ``agent_cache_ttl`` seconds. Misses (None) are not cached.
        """
        ns = namespace or self.default_namespace
        if self.agent_cache_ttl <= 0:
            return await self.get_agent(name, namespace=ns)
        key = (ns, name)
        hit = self._agent_cache.get(key)
        now = time.monotonic()
        if hit is not None and now - hit[0] < self.agent_cache_ttl:
            return hit[1]
        agent = await self.get_agent(name, namespace=ns)
        if agent is not None:
            if len(self._agent_cache) > 10_000:
                self._agent_cache.clear()
            self._agent_cache[key] = (now, agent)
        else:
            self._agent_cache.pop(key, None)
        return agent

    def invalidate_agent_cache(self, name: str, namespace: str | None = None) -> None:
        self._agent_cache.pop((namespace or self.default_namespace, name), None)
        self._agent_uids.pop((namespace or self.default_namespace, name), None)

    async def get_agent(self, name: str, namespace: str | None = None) -> AgentResponse | None:
        _, custom = self._require_connected()
        ns = namespace or self.default_namespace
        with ignore_404():
            obj = await custom.get_namespaced_custom_object(**_crd(ns, name=name))
            self._remember_agent_uid(ns, name, obj)
            return self._crd_to_agent_response(obj)
        return None

    def _remember_agent_uid(self, namespace: str, name: str, obj: dict[str, Any]) -> None:
        uid = str((obj.get("metadata") or {}).get("uid") or "")
        if uid:
            if len(self._agent_uids) > 10_000:
                self._agent_uids.clear()
            self._agent_uids[(namespace, name)] = (time.monotonic(), uid)

    async def get_agent_uid_cached(self, name: str, namespace: str | None = None) -> str | None:
        """The VoiceAgent's uid through the same short cache as :meth:`get_agent_cached`.

        Claims check that a pod's ownerReference names this uid. Every ``get_agent`` (so the
        call-setup spec read too) refreshes it, so a claim normally costs no extra request.
        """
        ns = namespace or self.default_namespace
        hit = self._agent_uids.get((ns, name))
        if (
            hit is not None
            and self.agent_cache_ttl > 0
            and time.monotonic() - hit[0] < self.agent_cache_ttl
        ):
            return hit[1]
        uid = await self.get_agent_uid(name, namespace=ns)
        if uid:
            self._agent_uids[(ns, name)] = (time.monotonic(), uid)
        else:
            self._agent_uids.pop((ns, name), None)
        return uid

    async def upsert_agent(
        self,
        name: str,
        spec: VoiceAgentSpec | None = None,
        namespace: str | None = None,
        *,
        mutate: Callable[[VoiceAgentSpec], VoiceAgentSpec] | None = None,
        expected_generation: int | None = None,
    ) -> AgentResponse:
        """Create or replace a VoiceAgent's spec.

        - ``mutate``: a change applied to the *latest* stored spec on every attempt, so a
          concurrent write to other fields (scaling, canary, secret digests) is kept instead of
          being overwritten by the caller's stale copy. Use it for field-scoped updates.
        - ``expected_generation``: for whole-spec writes built from an earlier read. If the
          spec changed since (``metadata.generation`` moved), :class:`AgentSpecConflictError`
          is raised instead of silently reverting the other change. Status writes don't bump
          ``generation``, so they never cause this.

        The object's labels, annotations, finalizers and owner references are carried over.
        """
        if spec is None and mutate is None:
            raise ValueError("upsert_agent needs spec or mutate")
        ns = namespace or self.default_namespace
        self.invalidate_agent_cache(name, ns)
        return await _retry_on_conflict(
            f"VoiceAgent {ns}/{name} update",
            lambda: self._upsert_agent_once(
                name, spec, ns, mutate=mutate, expected_generation=expected_generation
            ),
        )

    async def _upsert_agent_once(
        self,
        name: str,
        spec: VoiceAgentSpec | None,
        namespace: str | None,
        *,
        mutate: Callable[[VoiceAgentSpec], VoiceAgentSpec] | None = None,
        expected_generation: int | None = None,
    ) -> AgentResponse:
        _, custom = self._require_connected()
        ns = namespace or self.default_namespace
        with ignore_404():
            existing = await custom.get_namespaced_custom_object(**_crd(ns, name=name))
            meta = existing.get("metadata") or {}
            if expected_generation is not None and meta.get("generation") != expected_generation:
                raise AgentSpecConflictError(
                    f"VoiceAgent {ns}/{name} changed since it was read "
                    f"(generation {meta.get('generation')} != {expected_generation}); "
                    "re-read it and retry"
                )
            if mutate is not None:
                new_spec = mutate(VoiceAgentSpec.model_validate(existing.get("spec") or {}))
            else:
                assert spec is not None
                new_spec = spec
            body_meta: dict[str, Any] = {
                "name": name,
                "namespace": ns,
                "resourceVersion": meta["resourceVersion"],
            }
            for key in ("labels", "annotations", "finalizers", "ownerReferences"):
                if meta.get(key):
                    body_meta[key] = meta[key]
            body = {
                "apiVersion": CRD_API_VERSION,
                "kind": CRD_KIND,
                "metadata": body_meta,
                "spec": new_spec.model_dump(mode="json", exclude_none=True),
            }
            updated = await custom.replace_namespaced_custom_object(
                **_crd(ns, name=name, body=body)
            )
            return self._crd_to_agent_response(updated)
        if spec is None:
            raise AgentNotFoundError(f"VoiceAgent {ns}/{name} not found")
        body = {
            "apiVersion": CRD_API_VERSION,
            "kind": CRD_KIND,
            "metadata": {"name": name, "namespace": ns},
            "spec": spec.model_dump(mode="json", exclude_none=True),
        }
        created = await custom.create_namespaced_custom_object(**_crd(ns, body=body))
        return self._crd_to_agent_response(created)

    async def scale_agent(
        self, name: str, min_agents: int, max_agents: int, namespace: str | None = None
    ) -> AgentResponse | None:
        _, custom = self._require_connected()
        ns = namespace or self.default_namespace
        self.invalidate_agent_cache(name, ns)
        with ignore_404():
            patched = await custom.patch_namespaced_custom_object(
                **_crd(
                    ns,
                    name=name,
                    body={"spec": {"scaling": {"minAgents": min_agents, "maxAgents": max_agents}}},
                    _content_type="application/merge-patch+json",
                )
            )
            self.invalidate_agent_cache(name, ns)
            return self._crd_to_agent_response(patched)
        return None

    # Methods (not just module functions) so callers and test fakes can use self.<name>.
    code_configmap_name = staticmethod(constants.code_configmap_name)
    canary_code_configmap_name = staticmethod(constants.canary_code_configmap_name)

    async def get_agent_uid(self, name: str, namespace: str | None = None) -> str | None:
        _, custom = self._require_connected()
        ns = namespace or self.default_namespace
        with ignore_404():
            obj = await custom.get_namespaced_custom_object(**_crd(ns, name=name))
            return str((obj.get("metadata") or {}).get("uid") or "") or None
        return None

    async def upsert_agent_code_configmap(
        self,
        agent_name: str,
        code: str,
        namespace: str | None = None,
        owner_uid: str | None = None,
        cm_name_override: str | None = None,
    ) -> str:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        cm_name = cm_name_override or self.code_configmap_name(agent_name)
        owner_refs = (
            [
                client.V1OwnerReference(
                    api_version=CRD_API_VERSION,
                    kind=CRD_KIND,
                    name=agent_name,
                    uid=owner_uid,
                    controller=True,
                    block_owner_deletion=True,
                )
            ]
            if owner_uid
            else None
        )

        def _fresh_body() -> client.V1ConfigMap:
            return client.V1ConfigMap(
                metadata=client.V1ObjectMeta(
                    name=cm_name,
                    namespace=ns,
                    labels={
                        LABEL_MANAGED_BY: MANAGED_BY_VALUE,
                        LABEL_AGENT: agent_name,
                        "voiceplane.io/component": "agent-code",
                    },
                    owner_references=list(owner_refs) if owner_refs else None,
                ),
                data={"bot.py": code},
            )

        for attempt in range(3):
            with ignore_404():
                existing = await core.read_namespaced_config_map(name=cm_name, namespace=ns)
                labels = (existing.metadata.labels or {}) if existing.metadata else {}
                if labels.get(LABEL_MANAGED_BY) != MANAGED_BY_VALUE:
                    raise PermissionError(
                        f"Refusing to overwrite unmanaged ConfigMap '{cm_name}' in '{ns}'"
                    )
                owner_agent = labels.get(LABEL_AGENT)
                if owner_agent and owner_agent != agent_name:
                    # The legacy canary name of "foo" equals the stable name of
                    # "foo-canary"; never let one agent overwrite another agent's code.
                    raise PermissionError(
                        f"ConfigMap '{cm_name}' in '{ns}' holds code of agent '{owner_agent}'"
                    )
                body = _fresh_body()
                body.metadata.labels = {**labels, **(body.metadata.labels or {})}
                merged_annotations = (
                    dict(existing.metadata.annotations or {}) if existing.metadata else None
                )
                if merged_annotations:
                    body.metadata.annotations = merged_annotations
                if existing.metadata and existing.metadata.resource_version:
                    body.metadata.resource_version = existing.metadata.resource_version
                if not owner_refs and existing.metadata and existing.metadata.owner_references:
                    body.metadata.owner_references = existing.metadata.owner_references
                try:
                    await core.replace_namespaced_config_map(name=cm_name, namespace=ns, body=body)
                    return cm_name
                except ApiException as exc:
                    if exc.status == 409 and attempt < 2:
                        continue
                    raise
            try:
                await core.create_namespaced_config_map(namespace=ns, body=_fresh_body())
                return cm_name
            except ApiException as exc:
                if exc.status == 409 and attempt < 2:
                    continue
                raise
        return cm_name

    async def attach_code_configmap_owner(
        self,
        agent_name: str,
        owner_uid: str,
        namespace: str | None = None,
        cm_name_override: str | None = None,
    ) -> None:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        cm_name = cm_name_override or self.code_configmap_name(agent_name)
        patch = {
            "metadata": {
                "ownerReferences": [
                    {
                        "apiVersion": CRD_API_VERSION,
                        "kind": CRD_KIND,
                        "name": agent_name,
                        "uid": owner_uid,
                        "controller": True,
                        "blockOwnerDeletion": True,
                    }
                ]
            }
        }
        with ignore_404():
            await core.patch_namespaced_config_map(name=cm_name, namespace=ns, body=patch)

    async def get_agent_code(
        self, agent_name: str, namespace: str | None = None, cm_name_override: str | None = None
    ) -> tuple[str, str] | None:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        cm_name = cm_name_override or self.code_configmap_name(agent_name)
        with ignore_404():
            cm = await core.read_namespaced_config_map(name=cm_name, namespace=ns)
            code = (cm.data or {}).get("bot.py")
            if code is not None:
                return cm_name, code
        return None

    async def delete_agent_code_configmap(
        self, agent_name: str, namespace: str | None = None, cm_name_override: str | None = None
    ) -> bool:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        cm_name = cm_name_override or self.code_configmap_name(agent_name)
        with ignore_404():
            existing = await core.read_namespaced_config_map(name=cm_name, namespace=ns)
            labels = (existing.metadata.labels or {}) if existing.metadata else {}
            if labels.get(LABEL_MANAGED_BY) != MANAGED_BY_VALUE:
                return False
            owner_agent = labels.get(LABEL_AGENT)
            if owner_agent and owner_agent != agent_name:
                return False  # another agent's code (legacy canary name collision)
            await core.delete_namespaced_config_map(name=cm_name, namespace=ns)
            return True
        return False

    async def delete_agent(self, name: str, namespace: str | None = None) -> bool:
        _, custom = self._require_connected()
        ns = namespace or self.default_namespace
        self.invalidate_agent_cache(name, ns)
        with ignore_404():
            await custom.delete_namespaced_custom_object(**_crd(ns, name=name))
            # Explicitly clean up managed bot.py & canary ConfigMaps in addition to K8s GC
            await self.delete_agent_code_configmap(name, namespace=ns)
            for canary_cm in (
                self.canary_code_configmap_name(name),
                constants.legacy_canary_code_configmap_name(name),
            ):
                await self.delete_agent_code_configmap(
                    name, namespace=ns, cm_name_override=canary_cm
                )
            return True
        return False

    # ---------- Pods & Logs ----------

    async def list_pods(
        self, agent_name: str | None = None, namespace: str | None = None
    ) -> list[PodSummary]:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        selector = f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE}"
        if agent_name:
            selector = f"{LABEL_AGENT}={agent_name},{selector}"
        pods = await self._list_in_namespaces(
            ns, lambda target: core.list_namespaced_pod(namespace=target, label_selector=selector)
        )
        summaries: list[PodSummary] = []
        for pod in pods:
            d = pod.to_dict()
            meta = d.get("metadata") or {}
            labels = meta.get("labels") or {}
            status = d.get("status") or {}
            spec = d.get("spec") or {}
            conditions = status.get("conditions") or []
            ready = any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions)
            waiting_reason: str | None = None
            waiting_message: str | None = None
            c_statuses = list(
                status.get("init_container_statuses") or status.get("initContainerStatuses") or []
            ) + list(status.get("container_statuses") or status.get("containerStatuses") or [])
            for cs in c_statuses:
                if not isinstance(cs, dict):
                    continue
                cs_state = cs.get("state") or {}
                waiting = cs_state.get("waiting")
                if isinstance(waiting, dict) and waiting.get("reason"):
                    waiting_reason = str(waiting["reason"])
                    msg = waiting.get("message")
                    if not msg:
                        last_term = (cs.get("last_state") or cs.get("lastState") or {}).get(
                            "terminated"
                        )
                        if isinstance(last_term, dict):
                            msg = last_term.get("message") or last_term.get("reason")
                    waiting_message = str(msg) if msg else None
                    break
                terminated = cs_state.get("terminated")
                if isinstance(terminated, dict) and not ready:
                    exit_code = terminated.get("exit_code", terminated.get("exitCode", 0))
                    term_reason = terminated.get("reason")
                    if exit_code not in (0, None) or term_reason not in (None, "Completed"):
                        waiting_reason = str(term_reason or f"ExitCode:{exit_code}")
                        msg = terminated.get("message")
                        waiting_message = str(msg) if msg else None
                        break
            created_at = meta.get("creation_timestamp")
            summaries.append(
                PodSummary(
                    name=meta["name"],
                    namespace=meta["namespace"],
                    agentName=labels.get(LABEL_AGENT, ""),
                    revision=labels.get(LABEL_REVISION, ""),
                    state=labels.get(LABEL_STATE, PodState.PENDING.value),
                    podIp=status.get("pod_ip"),
                    sessionId=labels.get(LABEL_SESSION_ID),
                    ready=ready,
                    phase=status.get("phase") or "Pending",
                    createdAt=(
                        created_at.isoformat()
                        if hasattr(created_at, "isoformat")
                        else str(created_at or "")
                    ),
                    nodeName=spec.get("node_name"),
                    terminating=meta.get("deletion_timestamp") is not None,
                    waitingReason=waiting_reason,
                    waitingMessage=waiting_message,
                )
            )
        return summaries

    # ---------- Managed pods: the warm pool (watch cache + conditional patches) ----------
    #
    # The Gateway may read pods only in the agents namespace and in tenant namespaces (its
    # tenant Role there), never cluster-wide: a label selector does not limit RBAC, and pod
    # specs carry env values. So the pod cache runs one list+watch per such namespace and
    # follows the set of tenant namespaces with a namespace watch
    # (docs/design/pool-state-in-kubernetes.md, "Scope").

    _MANAGED_SELECTOR = f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE}"
    _TENANT_SELECTOR = f"{LABEL_TENANT_NAMESPACE}=true"
    # Server-side watch timeout; the client timeout must outlast it (and the 30 s default
    # of _TimeoutApiClient would cut every watch short).
    _WATCH_TIMEOUT_SECONDS = 300

    def _watch_core_api(self) -> client.CoreV1Api:
        """CoreV1Api for long-running watches, on a connection pool of its own.

        Every tenant namespace holds one pod watch open (one HTTP/1.1 connection each). On
        the shared pool (100 connections) a few hundred tenants would starve claims and
        patches, so watches use a separate, unbounded pool.
        """
        core, _ = self._require_connected()
        return getattr(self, "_watch_core", None) or core

    @staticmethod
    async def _list_all_pages(
        list_call: Callable[..., Awaitable[Any]], **kwargs: Any
    ) -> tuple[list[dict[str, Any]], str]:
        """Paginated raw LIST; the first page's resourceVersion is the snapshot to watch from."""
        items: list[dict[str, Any]] = []
        list_rv = ""
        cont: str | None = None
        while True:
            page_kwargs: dict[str, Any] = {**kwargs, "limit": 500, "_preload_content": False}
            if cont:
                page_kwargs["_continue"] = cont
            page = await _read_json_response(await list_call(**page_kwargs))
            meta = page.get("metadata") or {}
            if not list_rv:
                list_rv = str(meta.get("resourceVersion") or "")
            items.extend(page.get("items") or [])
            cont = meta.get("continue") or None
            if not cont:
                return items, list_rv

    async def list_pod_namespaces(self) -> tuple[list[str], str]:
        """Namespaces whose agent pods the pool watches, plus the namespace LIST's RV.

        Every ``voiceplane.io/tenant=true`` namespace, and the agents namespace even when it
        is not labelled (the chart binds the Gateway's tenant Role there itself).
        """
        core, _ = self._require_connected()
        items, rv = await self._list_all_pages(
            core.list_namespace, label_selector=self._TENANT_SELECTOR
        )
        names = {str((i.get("metadata") or {}).get("name") or "") for i in items}
        names.discard("")
        names.add(self.default_namespace)
        return sorted(names), rv

    async def watch_pod_namespaces(self, resource_version: str) -> AsyncIterator[dict[str, Any]]:
        """Watch tenant namespaces from ``resource_version``; yields ``{"type", "object"}``.

        A namespace that stops matching the selector (deleted, or its tenant label removed)
        arrives as ``DELETED``. The agents namespace is always watched, so its ``DELETED`` is
        dropped. Raises ``ApiException(410)`` when the version has expired.
        """
        w = watch.Watch()
        try:
            async for event in w.stream(
                self._watch_core_api().list_namespace,
                label_selector=self._TENANT_SELECTOR,
                resource_version=resource_version,
                allow_watch_bookmarks=True,
                timeout_seconds=self._WATCH_TIMEOUT_SECONDS,
                _request_timeout=self._WATCH_TIMEOUT_SECONDS + 30,
            ):
                obj = event.get("raw_object") or {}
                etype = str(event.get("type") or "").upper()
                name = (obj.get("metadata") or {}).get("name")
                if etype == "DELETED" and name == self.default_namespace:
                    continue
                yield {"type": event.get("type"), "object": obj}
        finally:
            await w.close()

    async def list_namespace_pods(self, namespace: str) -> tuple[list[dict[str, Any]], str]:
        """Operator-managed pods in ``namespace`` as raw (camelCase) dicts, plus the list RV."""
        core, _ = self._require_connected()
        return await self._list_all_pages(
            core.list_namespaced_pod, namespace=namespace, label_selector=self._MANAGED_SELECTOR
        )

    async def watch_namespace_pods(
        self, namespace: str, resource_version: str
    ) -> AsyncIterator[dict[str, Any]]:
        """Watch managed pods in ``namespace`` from ``resource_version``.

        Yields ``{"type", "object"}``. Raises ``ApiException(410)`` when the version has
        expired; returns when the server ends the watch after ``_WATCH_TIMEOUT_SECONDS``.
        """
        w = watch.Watch()
        try:
            async for event in w.stream(
                self._watch_core_api().list_namespaced_pod,
                namespace=namespace,
                label_selector=self._MANAGED_SELECTOR,
                resource_version=resource_version,
                allow_watch_bookmarks=True,
                timeout_seconds=self._WATCH_TIMEOUT_SECONDS,
                _request_timeout=self._WATCH_TIMEOUT_SECONDS + 30,
            ):
                yield {"type": event.get("type"), "object": event.get("raw_object") or {}}
        finally:
            await w.close()

    async def json_patch_pod(
        self, pod_name: str, namespace: str, ops: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        """Apply a JSON Patch to a pod; returns the updated raw pod, or None if it is gone.

        A rejected patch raises :class:`PodPatchRejected`; a failed ``test`` (a lost race)
        is told apart from a broken patch by :attr:`PodPatchRejected.lost_race`.
        """
        core, _ = self._require_connected()
        try:
            resp = await core.patch_namespaced_pod(
                name=pod_name,
                namespace=namespace,
                body=ops,
                _content_type="application/json-patch+json",
                _preload_content=False,
            )
            return await _read_json_response(resp)
        except ApiException as exc:
            if exc.status == 404:
                return None
            if exc.status == 422:
                raise PodPatchRejected(_api_error_message(exc)) from exc
            raise

    async def read_pod_raw(self, pod_name: str, namespace: str) -> dict[str, Any] | None:
        """GET one pod as a raw dict (None if it does not exist)."""
        core, _ = self._require_connected()
        try:
            resp = await core.read_namespaced_pod(
                name=pod_name, namespace=namespace, _preload_content=False
            )
            return await _read_json_response(resp)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    async def stream_pod_logs(
        self,
        pod_name: str,
        namespace: str | None = None,
        tail_lines: int = 200,
        follow: bool = False,
    ) -> AsyncIterator[str]:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        # Only pods this platform manages; never arbitrary pods in the namespace.
        try:
            pod = await core.read_namespaced_pod(name=pod_name, namespace=ns)
        except ApiException as exc:
            if exc.status == 404:
                raise PermissionError(f"Pod '{pod_name}' not found") from exc
            raise
        labels = (pod.metadata.labels or {}) if pod.metadata else {}
        if labels.get(LABEL_MANAGED_BY) != MANAGED_BY_VALUE or not labels.get(LABEL_AGENT):
            raise PermissionError(f"Pod '{pod_name}' is not a managed agent pod")
        if not follow:
            logs = await core.read_namespaced_pod_log(
                name=pod_name, namespace=ns, tail_lines=tail_lines
            )
            for line in logs.splitlines():
                yield line
            return

        resp = await core.read_namespaced_pod_log(
            name=pod_name,
            namespace=ns,
            tail_lines=tail_lines,
            follow=True,
            _preload_content=False,
            # (connect, per-read) instead of the default total timeout: a followed log stream
            # stays open for as long as the viewer watches.
            _request_timeout=(10, 3600),
        )
        try:
            async for raw in resp.content:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                yield line
        finally:
            resp.close()

    # ---------- Cluster-Local Secrets ----------

    @staticmethod
    def _is_managed_secret(secret: Any) -> bool:
        labels = (secret.metadata.labels or {}) if secret and secret.metadata else {}
        return labels.get(LABEL_MANAGED_BY) == MANAGED_BY_VALUE

    async def list_secrets(
        self, namespace: str | None = None, *, include_external: bool = False
    ) -> list[SecretSetSummary]:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        selector = None if include_external else f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE}"
        found = await self._list_in_namespaces(
            ns,
            lambda target: core.list_namespaced_secret(namespace=target, label_selector=selector),
        )
        from voiceplane_gateway.auth_service import is_reserved_system_namespace

        attachable_types = {"Opaque", "kubernetes.io/dockerconfigjson"}
        items: list[SecretSetSummary] = []
        for s in found:
            if is_reserved_system_namespace(s.metadata.namespace or ""):
                continue
            managed = self._is_managed_secret(s)
            if include_external and not managed and (s.type or "Opaque") not in attachable_types:
                continue
            items.append(_secret_summary(s, with_created=True, managed=managed))
        items.sort(key=lambda item: (not item.managed, item.namespace, item.name))
        return items

    async def upsert_secret_set(
        self, name: str, data: dict[str, str], namespace: str | None = None
    ) -> SecretSetSummary:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        encoded = {k: base64.b64encode(v.encode("utf-8")).decode("ascii") for k, v in data.items()}

        def _fresh_secret() -> client.V1Secret:
            return client.V1Secret(
                metadata=client.V1ObjectMeta(
                    name=name,
                    namespace=ns,
                    labels={
                        LABEL_MANAGED_BY: MANAGED_BY_VALUE,
                        LABEL_SECRET_TYPE: "secret-set",
                    },
                ),
                type="Opaque",
                data=dict(encoded),
            )

        for attempt in range(3):
            with ignore_404():
                existing = await core.read_namespaced_secret(name=name, namespace=ns)
                if not self._is_managed_secret(existing):
                    raise PermissionError(
                        f"Secret '{name}' in '{ns}' is not managed by voiceplane-operator"
                    )
                secret_body = _fresh_secret()
                merged = dict(existing.data or {})
                merged.update(encoded)
                secret_body.data = merged
                if existing.metadata:
                    secret_body.metadata.labels = {
                        **(existing.metadata.labels or {}),
                        **(secret_body.metadata.labels or {}),
                    }
                    if existing.metadata.annotations:
                        secret_body.metadata.annotations = dict(existing.metadata.annotations)
                    if existing.metadata.resource_version:
                        secret_body.metadata.resource_version = existing.metadata.resource_version
                try:
                    updated = await core.replace_namespaced_secret(
                        name=name, namespace=ns, body=secret_body
                    )
                    return _secret_summary(updated)
                except ApiException as exc:
                    if exc.status == 409 and attempt < 2:
                        continue
                    raise
            try:
                created = await core.create_namespaced_secret(namespace=ns, body=_fresh_secret())
                return _secret_summary(created)
            except ApiException as exc:
                if exc.status == 409 and attempt < 2:
                    continue
                raise
        raise RuntimeError(f"Failed to upsert secret '{name}' in '{ns}' after conflict retries")

    async def upsert_image_pull_secret(
        self,
        name: str,
        server: str,
        username: str,
        password: str,
        email: str | None = None,
        namespace: str | None = None,
    ) -> SecretSetSummary:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        auth_raw = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        docker_cfg = {
            "auths": {
                server: {
                    "username": username,
                    "password": password,
                    "email": email or "",
                    "auth": auth_raw,
                }
            }
        }
        cfg_b64 = base64.b64encode(json.dumps(docker_cfg).encode("utf-8")).decode("ascii")

        def _fresh_pull_secret() -> client.V1Secret:
            return client.V1Secret(
                metadata=client.V1ObjectMeta(
                    name=name,
                    namespace=ns,
                    labels={
                        LABEL_MANAGED_BY: MANAGED_BY_VALUE,
                        LABEL_SECRET_TYPE: "image-pull-secret",
                    },
                ),
                type="kubernetes.io/dockerconfigjson",
                data={".dockerconfigjson": cfg_b64},
            )

        summary = {"default_type": "kubernetes.io/dockerconfigjson", "keys": [".dockerconfigjson"]}
        for attempt in range(3):
            with ignore_404():
                existing = await core.read_namespaced_secret(name=name, namespace=ns)
                if not self._is_managed_secret(existing):
                    raise PermissionError(
                        f"Secret '{name}' in '{ns}' is not managed by voiceplane-operator"
                    )
                secret_body = _fresh_pull_secret()
                if existing.metadata:
                    secret_body.metadata.labels = {
                        **(existing.metadata.labels or {}),
                        **(secret_body.metadata.labels or {}),
                    }
                    if existing.metadata.annotations:
                        secret_body.metadata.annotations = dict(existing.metadata.annotations)
                    if existing.metadata.resource_version:
                        secret_body.metadata.resource_version = existing.metadata.resource_version
                try:
                    updated = await core.replace_namespaced_secret(
                        name=name, namespace=ns, body=secret_body
                    )
                    return _secret_summary(updated, **summary)
                except ApiException as exc:
                    if exc.status == 409 and attempt < 2:
                        continue
                    raise
            try:
                created = await core.create_namespaced_secret(
                    namespace=ns, body=_fresh_pull_secret()
                )
                return _secret_summary(created, **summary)
            except ApiException as exc:
                if exc.status == 409 and attempt < 2:
                    continue
                raise
        raise RuntimeError(
            f"Failed to upsert image-pull secret '{name}' in '{ns}' after conflict retries"
        )

    async def delete_secret(self, name: str, namespace: str | None = None) -> bool:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        with ignore_404():
            existing = await core.read_namespaced_secret(name=name, namespace=ns)
            if not self._is_managed_secret(existing):
                return False
            await core.delete_namespaced_secret(name=name, namespace=ns)
            return True
        return False

    async def get_secret_value(
        self,
        key: str,
        namespace: str | None = None,
        secret_name: str | None = None,
    ) -> str | None:
        """Read a single managed secret key server-side (never exposed to browser clients)."""
        if not self.connected or self._core is None:
            return None
        ns = namespace or self.default_namespace
        if secret_name:
            try:
                sec = await self._core.read_namespaced_secret(name=secret_name, namespace=ns)
                if not self._is_managed_secret(sec):
                    return None
                raw = (sec.data or {}).get(key)
                if raw:
                    return base64.b64decode(raw).decode("utf-8")
            except ApiException:
                return None
            return None

        res = await self._core.list_namespaced_secret(
            namespace=ns, label_selector=f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE}"
        )
        for sec in res.items:
            raw = (sec.data or {}).get(key)
            if raw:
                return base64.b64decode(raw).decode("utf-8")
        return None

    async def get_secret_data(
        self,
        name: str,
        namespace: str | None = None,
        *,
        allow_external: bool = False,
    ) -> dict[str, str] | None:
        """Read all decoded key-value pairs of an Opaque secret server-side."""
        if not self.connected or self._core is None:
            return None
        ns = namespace or self.default_namespace
        try:
            sec = await self._core.read_namespaced_secret(name=name, namespace=ns)
        except ApiException:
            return None
        if sec.type and sec.type != "Opaque":
            return None
        if not allow_external and not self._is_managed_secret(sec):
            return None
        decoded: dict[str, str] = {}
        for k, raw in (sec.data or {}).items():
            if raw is None:
                continue
            try:
                decoded[k] = base64.b64decode(raw).decode("utf-8")
            except Exception:
                continue
        return decoded

    async def get_secret(self, name: str, namespace: str | None = None) -> SecretSetSummary | None:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        with ignore_404():
            s = await core.read_namespaced_secret(name=name, namespace=ns)
            if self._is_managed_secret(s):
                return _secret_summary(s, with_created=True)
        return None

    # ---------- Tenant namespace provisioning ----------

    async def _expand_namespaces(self, namespace: str) -> list[str]:
        """``*`` means every tenant namespace (label-selected), never the whole cluster."""
        if namespace != "*":
            return [namespace]
        if self._core is None:
            return []
        res = await self._core.list_namespace(label_selector=f"{LABEL_TENANT_NAMESPACE}=true")
        return [n.metadata.name for n in res.items]

    async def _list_in_namespaces(
        self, namespace: str, list_call: Callable[[str], Awaitable[Any]]
    ) -> list[Any]:
        """Run a namespaced list call in ``namespace`` (or every tenant namespace for ``*``).

        For ``*``, a tenant namespace the gateway may not read (403: e.g. one left labelled by
        an organization whose creation failed before its RoleBinding existed) is skipped with a
        warning, so one broken tenant does not take down the all-organizations view. Any other
        error, and every error for a single namespace, still propagates.
        """
        targets = await self._expand_namespaces(namespace)
        # Bounded fan-out: an all-organizations view over 1,000 tenants must not queue the
        # call-setup requests behind 1,000 parallel LISTs on the shared connection pool.
        limit = asyncio.Semaphore(_NAMESPACE_FANOUT_LIMIT)

        async def _bounded(target: str) -> Any:
            async with limit:
                return await list_call(target)

        results = await asyncio.gather(
            *(_bounded(target) for target in targets), return_exceptions=namespace == "*"
        )
        items: list[Any] = []
        for target, res in zip(targets, results, strict=True):
            if isinstance(res, BaseException):
                if isinstance(res, ApiException) and res.status == 403:
                    logger.warning(
                        "Skipping tenant namespace %s in a cluster-wide listing: the gateway has "
                        "no access there (register the organization again to repair its RBAC)",
                        target,
                    )
                    continue
                raise res
            items.extend(res.items)
        return items

    async def get_secret_type(self, name: str, namespace: str) -> str | None:
        if not self.connected or self._core is None:
            return None
        with ignore_404():
            sec = await self._core.read_namespaced_secret(name=name, namespace=namespace)
            return sec.type or "Opaque"
        return None

    async def ensure_namespace(self, name: str) -> bool:
        """Create a tenant namespace, or accept an existing one only if it is a tenant.

        Existing namespaces without the ``voiceplane.io/tenant=true`` label (default, argocd,
        vault, monitoring, ...) are never adopted. Returns True when the namespace was created
        by this call (so it cannot hold a previous tenant's objects).
        """
        if not self.connected or self._core is None:
            return False
        existing = None
        with ignore_404():
            existing = await self._core.read_namespace(name=name)
        if existing is None:
            body = {
                "apiVersion": "v1",
                "kind": "Namespace",
                "metadata": {
                    "name": name,
                    "labels": {
                        LABEL_MANAGED_BY: MANAGED_BY_VALUE,
                        LABEL_TENANT_NAMESPACE: "true",
                        "pod-security.kubernetes.io/enforce": "restricted",
                        "pod-security.kubernetes.io/audit": "restricted",
                        "pod-security.kubernetes.io/warn": "restricted",
                    },
                },
            }
            await self._core.create_namespace(body=body)
            return True
        if (existing.metadata and existing.metadata.deletion_timestamp) or (
            existing.status and existing.status.phase == "Terminating"
        ):
            raise NamespaceTerminatingError(
                f"Namespace '{name}' is still being deleted; try again once it is gone"
            )
        labels = (existing.metadata.labels or {}) if existing.metadata else {}
        if labels.get(LABEL_TENANT_NAMESPACE) != "true":
            raise PermissionError(
                f"Namespace '{name}' exists and is not a Voiceplane tenant namespace; "
                "refusing to adopt it"
            )
        return False

    async def list_tenant_leftovers(self, namespace: str) -> list[str]:
        """Voiceplane-managed objects still in ``namespace`` (``kind/name``).

        A tenant namespace that still holds VoiceAgents or managed Secrets/ConfigMaps belonged
        to a previous project; adopting it would hand that data to the new project.
        """
        if not self.connected or self._core is None:
            return []
        core, custom = self._require_connected()
        managed = f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE}"
        found: list[str] = []
        with ignore_404():
            agents = await custom.list_namespaced_custom_object(**_crd(namespace))
            found += [
                f"voiceagent/{(i.get('metadata') or {}).get('name')}"
                for i in agents.get("items", [])
            ]
        with ignore_404():
            secrets = await core.list_namespaced_secret(namespace=namespace, label_selector=managed)
            found += [f"secret/{s.metadata.name}" for s in secrets.items]
        with ignore_404():
            cms = await core.list_namespaced_config_map(namespace=namespace, label_selector=managed)
            found += [f"configmap/{c.metadata.name}" for c in cms.items]
        return found

    async def delete_tenant_namespace(self, namespace: str, *, protected: set[str]) -> bool:
        """Delete a tenant namespace that Voiceplane itself created, with everything left in it.

        Returns True when deletion was requested (or the namespace is already gone) and False
        when the namespace is kept: one in ``protected`` (the platform's own namespaces), a
        reserved system namespace, or a namespace the gateway did not create (no
        ``managed-by=voiceplane-operator`` + ``voiceplane.io/tenant=true`` labels, e.g. one a
        platform team pre-created and the gateway adopted). The chart's admission policy holds
        the gateway to the same rule. Deletion is asynchronous: the namespace is Terminating
        until Kubernetes has removed its contents.
        """
        if not self.connected or self._core is None:
            return False
        from voiceplane_gateway.auth_service import is_reserved_system_namespace

        if namespace in protected or is_reserved_system_namespace(namespace):
            return False
        existing = None
        with ignore_404():
            existing = await self._core.read_namespace(name=namespace)
        if existing is None:
            return True
        labels = (existing.metadata.labels or {}) if existing.metadata else {}
        if (
            labels.get(LABEL_TENANT_NAMESPACE) != "true"
            or labels.get(LABEL_MANAGED_BY) != MANAGED_BY_VALUE
        ):
            return False
        with ignore_404():
            await self._core.delete_namespace(name=namespace)
        return True

    async def decommission_tenant_namespace(self, namespace: str) -> None:
        """Delete every VoiceAgent and managed Secret/ConfigMap in a tenant namespace.

        Fails closed: any error propagates so the project is not deleted with data left behind.
        A namespace the gateway created is then removed by :meth:`delete_tenant_namespace`; one
        it only adopted is kept, and refused for adoption by :meth:`list_tenant_leftovers` if
        anything managed remains.
        """
        if not self.connected or self._core is None:
            return
        core, _ = self._require_connected()
        for agent in await self.list_agents(namespace=namespace):
            await self.delete_agent(agent.name, namespace=namespace)
        managed = f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE}"
        secrets = await core.list_namespaced_secret(namespace=namespace, label_selector=managed)
        for s in secrets.items:
            with ignore_404():
                await core.delete_namespaced_secret(name=s.metadata.name, namespace=namespace)
        cms = await core.list_namespaced_config_map(namespace=namespace, label_selector=managed)
        for c in cms.items:
            with ignore_404():
                await core.delete_namespaced_config_map(name=c.metadata.name, namespace=namespace)

    async def ensure_tenant_isolation(self, namespace: str, settings: Any) -> None:
        """Bind tenant roles and apply NetworkPolicy, ResourceQuota and LimitRange.

        Fails closed: any error propagates so callers do not activate a project (or deploy an
        agent) in a namespace without isolation. A 409 is retried: every step is an idempotent
        read-then-create-or-replace, and Kubernetes controllers rewrite the ResourceQuota/PDB
        status (bumping resourceVersion) whenever pods come and go, so a busy warm pool makes
        the replace lose that race now and then.
        """
        if not self.connected:
            return
        await _retry_on_conflict(
            f"Tenant isolation write in {namespace}",
            lambda: self._ensure_tenant_isolation_once(namespace, settings),
        )

    async def _ensure_tenant_isolation_once(self, namespace: str, settings: Any) -> None:
        await self._ensure_role_bindings(namespace, settings)
        await self.ensure_project_network_policy(
            namespace,
            gateway_namespace=settings.control_plane_namespace,
            spec=settings.parsed_agent_network_policy_spec(),
        )
        if getattr(settings, "tenant_active_calls_pdb_enabled", True):
            await self.ensure_active_calls_pdb(namespace)
        quota = settings.parsed_tenant_resource_quota()
        if quota:
            await self._apply_core_object(
                "resource_quota",
                namespace,
                {
                    "apiVersion": "v1",
                    "kind": "ResourceQuota",
                    "metadata": {
                        "name": "voiceplane-tenant-quota",
                        "labels": {LABEL_MANAGED_BY: MANAGED_BY_VALUE},
                    },
                    "spec": {"hard": quota},
                },
            )
        limits = settings.parsed_tenant_limit_range()
        if limits:
            await self._apply_core_object(
                "limit_range",
                namespace,
                {
                    "apiVersion": "v1",
                    "kind": "LimitRange",
                    "metadata": {
                        "name": "voiceplane-tenant-limits",
                        "labels": {LABEL_MANAGED_BY: MANAGED_BY_VALUE},
                    },
                    "spec": {"limits": limits},
                },
            )

    async def _apply_core_object(self, kind: str, namespace: str, body: dict[str, Any]) -> None:
        assert self._core is not None
        name = body["metadata"]["name"]
        read = getattr(self._core, f"read_namespaced_{kind}")
        create = getattr(self._core, f"create_namespaced_{kind}")
        replace = getattr(self._core, f"replace_namespaced_{kind}")
        current = None
        with ignore_404():
            current = await read(name=name, namespace=namespace)
        if current is None:
            await create(namespace=namespace, body=body)
            return
        body["metadata"]["resourceVersion"] = current.metadata.resource_version
        await replace(name=name, namespace=namespace, body=body)

    async def ensure_tenant_role_bindings(self, namespace: str, settings: Any) -> None:
        """Grant the gateway/operator their tenant roles in ``namespace`` (needed before the
        gateway can even list objects there, e.g. for the leftover check)."""
        if not self.connected:
            return
        await self._ensure_role_bindings(namespace, settings)

    async def refresh_tenant_role_bindings(self, settings: Any) -> int:
        """Create any missing tenant RoleBindings in every tenant namespace; returns the number
        of namespaces checked.

        The bindings are named after the tenant ClusterRoles, which the chart names per release
        and namespace. After those names change (chart 0.1 -> 0.2) the existing namespaces still
        hold the old bindings, which point at deleted ClusterRoles: without this the operator
        cannot reconcile the agents there until something deploys into the namespace again.
        Best effort per namespace: one that fails is logged and skipped.
        """
        if not self.connected or self._rbac is None:
            return 0
        checked = 0
        for namespace in await self._expand_namespaces("*"):
            try:
                await self._ensure_role_bindings(namespace, settings)
                checked += 1
            except ApiException as exc:
                logger.warning(
                    "Could not refresh tenant RoleBindings in %s: %s", namespace, exc.reason
                )
        return checked

    async def _ensure_role_bindings(self, namespace: str, settings: Any) -> None:
        """Bind the gateway/operator tenant ClusterRoles in this namespace only."""
        if self._rbac is None:
            return
        pairs = [
            (settings.gateway_tenant_clusterrole, settings.gateway_service_account),
            (settings.operator_tenant_clusterrole, settings.operator_service_account),
        ]
        for role, account in pairs:
            if not role or not account:
                continue
            body = {
                "apiVersion": "rbac.authorization.k8s.io/v1",
                "kind": "RoleBinding",
                "metadata": {
                    "name": role,
                    "namespace": namespace,
                    "labels": {LABEL_MANAGED_BY: MANAGED_BY_VALUE},
                },
                "roleRef": {
                    "apiGroup": "rbac.authorization.k8s.io",
                    "kind": "ClusterRole",
                    "name": role,
                },
                "subjects": [
                    {
                        "kind": "ServiceAccount",
                        "name": account,
                        "namespace": settings.control_plane_namespace,
                    }
                ],
            }
            existing = None
            with ignore_404():
                existing = await self._rbac.read_namespaced_role_binding(
                    name=role, namespace=namespace
                )
            if existing is None:
                await self._rbac.create_namespaced_role_binding(namespace=namespace, body=body)

    @staticmethod
    def default_agent_network_policy_spec(gateway_namespace: str) -> dict[str, Any]:
        """Fallback agent isolation policy when the chart does not supply one.

        DNS only to kube-dns; control-plane access only to named components on their
        service ports; public internet minus private, CGNAT, metadata and reserved ranges.
        """
        cp_ns = {"kubernetes.io/metadata.name": gateway_namespace}

        def component(name: str, ports: list[dict[str, Any]]) -> dict[str, Any]:
            return {
                "to": [
                    {
                        "namespaceSelector": {"matchLabels": cp_ns},
                        "podSelector": {"matchLabels": {"app.kubernetes.io/component": name}},
                    }
                ],
                "ports": ports,
            }

        return {
            "podSelector": {"matchLabels": {LABEL_MANAGED_BY: MANAGED_BY_VALUE}},
            "policyTypes": ["Ingress", "Egress"],
            "ingress": [
                {
                    "from": [
                        {
                            "namespaceSelector": {"matchLabels": cp_ns},
                            "podSelector": {
                                "matchLabels": {"app.kubernetes.io/component": "gateway"}
                            },
                        }
                    ],
                    "ports": [{"protocol": "TCP", "port": 8080}],
                }
            ],
            "egress": [
                {
                    "to": [
                        {
                            "namespaceSelector": {
                                "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
                            },
                            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}},
                        }
                    ],
                    "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
                },
                component("gateway", [{"protocol": "TCP", "port": 8000}]),
                component(
                    "livekit",
                    [
                        {"protocol": "TCP", "port": 7880},
                        {"protocol": "TCP", "port": 7881},
                        {"protocol": "UDP", "port": 50000, "endPort": 60000},
                    ],
                ),
                component(
                    "coturn",
                    [
                        {"protocol": "UDP", "port": 3478},
                        {"protocol": "TCP", "port": 3478},
                        {"protocol": "UDP", "port": 49152, "endPort": 65535},
                    ],
                ),
                {
                    "to": [
                        {
                            "ipBlock": {
                                "cidr": "0.0.0.0/0",
                                "except": [
                                    "0.0.0.0/8",
                                    "10.0.0.0/8",
                                    "100.64.0.0/10",
                                    "127.0.0.0/8",
                                    "169.254.0.0/16",
                                    "172.16.0.0/12",
                                    "192.0.0.0/24",
                                    "192.168.0.0/16",
                                    "198.18.0.0/15",
                                    "224.0.0.0/4",
                                    "240.0.0.0/4",
                                ],
                            }
                        }
                    ]
                },
            ],
        }

    async def ensure_project_network_policy(
        self,
        namespace: str,
        gateway_namespace: str = "voiceplane-system",
        spec: dict[str, Any] | None = None,
    ) -> None:
        """Apply (create or correct) the agent isolation NetworkPolicy; fail closed.

        An existing policy with the right name but different contents is overwritten, so a
        same-named permissive policy cannot stand in for the real one.
        """
        if not self.connected or self._networking is None:
            return
        desired_spec = spec or self.default_agent_network_policy_spec(gateway_namespace)
        body = {
            "apiVersion": "networking.k8s.io/v1",
            "kind": "NetworkPolicy",
            "metadata": {
                "name": AGENT_NETWORK_POLICY_NAME,
                "namespace": namespace,
                "labels": {LABEL_MANAGED_BY: MANAGED_BY_VALUE},
            },
            "spec": desired_spec,
        }
        current = None
        with ignore_404():
            current = await self._networking.read_namespaced_network_policy(
                name=AGENT_NETWORK_POLICY_NAME, namespace=namespace
            )
        if current is None:
            await self._networking.create_namespaced_network_policy(namespace=namespace, body=body)
            return
        current_spec = self._api_client.sanitize_for_serialization(current.spec)
        if current_spec != desired_spec:
            logger.warning(
                "NetworkPolicy %s/%s differs from the platform policy; replacing it",
                namespace,
                AGENT_NETWORK_POLICY_NAME,
            )
            body["metadata"]["resourceVersion"] = current.metadata.resource_version
            await self._networking.replace_namespaced_network_policy(
                name=AGENT_NETWORK_POLICY_NAME, namespace=namespace, body=body
            )

    async def ensure_active_calls_pdb(self, namespace: str) -> None:
        """Ensure a PodDisruptionBudget protecting active and draining agent pods."""
        if not self.connected or self._policy is None:
            return
        body: dict[str, Any] = {
            "apiVersion": "policy/v1",
            "kind": "PodDisruptionBudget",
            "metadata": {
                "name": AGENT_ACTIVE_PDB_NAME,
                "namespace": namespace,
                "labels": {LABEL_MANAGED_BY: MANAGED_BY_VALUE},
            },
            "spec": {
                "maxUnavailable": 0,
                "unhealthyPodEvictionPolicy": "AlwaysAllow",
                "selector": {
                    "matchLabels": {LABEL_MANAGED_BY: MANAGED_BY_VALUE},
                    "matchExpressions": [
                        {
                            "key": LABEL_STATE,
                            "operator": "In",
                            "values": [PodState.ACTIVE.value, PodState.DRAINING.value],
                        }
                    ],
                },
            },
        }
        try:
            current = None
            with ignore_404():
                current = await self._policy.read_namespaced_pod_disruption_budget(
                    name=AGENT_ACTIVE_PDB_NAME, namespace=namespace
                )
            if current is None:
                await self._policy.create_namespaced_pod_disruption_budget(
                    namespace=namespace, body=body
                )
                return
            # In the chart's agents namespace Helm owns the same-named PDB: leave it (and its
            # Helm metadata) alone unless its spec drifted, as for the NetworkPolicy.
            current_spec = self._api_client.sanitize_for_serialization(current.spec)
            if current_spec == body["spec"]:
                return
            if current.metadata and current.metadata.resource_version:
                body["metadata"]["resourceVersion"] = current.metadata.resource_version
            await self._policy.replace_namespaced_pod_disruption_budget(
                name=AGENT_ACTIVE_PDB_NAME, namespace=namespace, body=body
            )
        except ApiException as exc:
            if exc.status in (404, 405):
                logger.debug("policy/v1 PodDisruptionBudget unsupported in %s: %s", namespace, exc)
                return
            raise

    async def delete_secret_key(self, name: str, key: str, namespace: str | None = None) -> bool:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        with ignore_404():
            existing = await core.read_namespaced_secret(name=name, namespace=ns)
            if not self._is_managed_secret(existing):
                return False
            data = dict(existing.data or {})
            if key not in data:
                return False
            del data[key]
            existing.data = data
            await core.replace_namespaced_secret(name=name, namespace=ns, body=existing)
            return True
        return False


def compute_secret_digest(secret_data: dict[str, str]) -> str:
    """Compute a deterministic 12-char SHA-256 hex digest over sorted (k, v) secret pairs."""
    raw = json.dumps(sorted(secret_data.items()), separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def _agent_references_secret(spec: VoiceAgentSpec, secret_name: str) -> bool:
    if secret_name in (spec.secretRefs or []):
        return True
    tr = spec.transports
    for sub in (tr.livekit, tr.daily, tr.smallwebrtc, tr.sip):
        if getattr(sub, "secretRef", None) == secret_name:
            return True
    return bool(spec.canary is not None and secret_name in (spec.canary.secretRefs or []))


async def roll_agents_using_secret(
    ctx: GatewayContext,
    namespace: str,
    secret_name: str,
    *,
    created_by: str | None = None,
) -> list[str]:
    """Update secretDigests on any VoiceAgent in ``namespace`` referencing ``secret_name``.

    Each agent is rolled on its own: one failing agent is logged and the rest still roll.
    Raises :class:`SecretRollError` listing the failures after trying them all.
    """
    if not ctx.k8s.connected:
        return []
    secret_data = await ctx.k8s.get_secret_data(
        secret_name, namespace=namespace, allow_external=True
    )
    if secret_data is None:
        return []
    digest = compute_secret_digest(secret_data)
    rolled: list[str] = []
    failed: dict[str, str] = {}

    def _with_digest(latest: VoiceAgentSpec) -> VoiceAgentSpec:
        digests = dict(latest.secretDigests)
        digests[secret_name] = digest
        return latest.model_copy(update={"secretDigests": digests})

    for agent in await ctx.k8s.list_agents(namespace=namespace):
        if not _agent_references_secret(agent.spec, secret_name):
            continue
        if agent.spec.secretDigests.get(secret_name) == digest:
            continue
        try:
            res = await ctx.k8s.upsert_agent(
                name=agent.name, namespace=namespace, mutate=_with_digest
            )
            spec = res.spec
            bot_code: str | None = None
            if spec.codeConfigMap:
                found = await ctx.k8s.get_agent_code(agent.name, namespace=namespace)
                if found is not None:
                    bot_code = found[1]
            await ctx.sessions.record_agent_revision(
                namespace=namespace,
                agent_name=agent.name,
                revision=compute_revision(spec),
                spec_dict=spec.model_dump(mode="json", exclude_none=True),
                bot_code=bot_code,
                created_by=created_by,
                note=f"Secret '{secret_name}' updated",
            )
        except Exception as exc:
            logger.warning(
                "Rolling agent %s/%s for secret %s failed: %s",
                namespace,
                agent.name,
                secret_name,
                exc,
            )
            failed[agent.name] = str(exc)
            continue
        rolled.append(agent.name)
    if failed:
        raise SecretRollError(rolled, failed)
    return rolled
