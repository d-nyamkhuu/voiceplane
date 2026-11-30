"""Shared gateway test harness.

Fixtures: ``redis``, ``store``, ``k8s`` (an :class:`InMemoryK8s`), ``gateway_app`` (app
factory taking settings overrides), ``hardened_gateway`` (a running gateway on the hardened
settings profile from ``gateway_profiles``), ``asgi_client``, ``gateway_settings`` / ``app`` /
``client`` / ``admin_headers`` (a default running gateway), ``login``, ``register_warm_pod``,
``free_port`` and ``live_server``.

Helpers are only reachable through fixtures: tests never ``import conftest``, because
``tests/unit`` may carry a conftest of its own and the module name would be ambiguous.
Plain helper modules that live beside this file (``helm_render``, ``gateway_profiles``) are
imported directly: ``tests/`` is put on ``sys.path`` here for every test directory.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import socket
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import fakeredis.aioredis
import httpx
import jsonpatch
import jsonpointer
import pytest
import uvicorn
from fastapi import FastAPI
from voiceplane_common.constants import (
    ANNOTATION_POD_PORT,
    LABEL_AGENT,
    LABEL_MANAGED_BY,
    LABEL_REVISION,
    LABEL_SESSION_ID,
    LABEL_STATE,
    MANAGED_BY_VALUE,
    PodState,
)
from voiceplane_common.crd import PoolCounts, VoiceAgentSpec, compute_revision
from voiceplane_common.models import AgentResponse, PodSummary, SecretSetSummary
from voiceplane_gateway.auth_service import SECURE_SESSION_COOKIE_NAME, SESSION_COOKIE_NAME
from voiceplane_gateway.config import GatewaySettings
from voiceplane_gateway.db import SessionStore
from voiceplane_gateway.k8s_client import K8sControlPlane, PodPatchRejected
from voiceplane_gateway.main import create_gateway_app

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)

DOCKER_CONFIG_SECRET_TYPE = "kubernetes.io/dockerconfigjson"

Key = tuple[str, str]


class InMemoryK8s(K8sControlPlane):
    """Connected in-memory stand-in for every ``K8sControlPlane`` method the gateway calls.

    All state is keyed by ``(namespace, name)`` except ``pods`` (keyed by pod name, with the
    namespace on the ``PodSummary``). Secrets hold decoded data; ``secret_types`` overrides a
    Secret's type (default ``Opaque``). Every ConfigMap and Secret counts as managed.

    Managed agent pods live in ``raw_pods`` as API-shaped dicts (see :meth:`add_pod`): they are
    listed and watched like the API server does for the Gateway's pod cache, and patched with a
    real JSON Patch implementation, so a failed ``test`` is a lost race and a malformed patch
    fails the same way it would against a cluster. ``pods`` mirrors them as ``PodSummary``.
    """

    def __init__(self, default_namespace: str = "voiceplane-agents") -> None:
        super().__init__(default_namespace=default_namespace)
        self.connected = True
        self.agents: dict[Key, AgentResponse] = {}
        self.configmaps: dict[Key, str] = {}
        self.configmap_owners: dict[Key, str] = {}
        self.pods: dict[str, PodSummary] = {}
        self.pod_logs: dict[Key, list[str]] = {}
        self.patched_pods: list[tuple[str, str, PodState, str | None]] = []
        self.gone_pods: set[str] = set()
        self.agent_cache_ttl = 0.0  # tests mutate self.agents directly
        self._agent_cache = {}
        self.secrets: dict[Key, dict[str, str]] = {}
        self.secret_types: dict[Key, str] = {}
        self.namespaces: set[str] = {default_namespace}
        # Namespaces ensure_namespace() created (so delete_tenant_namespace may remove them),
        # and ones still Terminating after a deletion.
        self.created_namespaces: set[str] = set()
        self.terminating_namespaces: set[str] = set()
        self.network_policies: set[str] = set()
        self.raw_pods: dict[Key, dict[str, Any]] = {}
        self._rv = 1000
        self._pod_events: list[tuple[int, dict[str, Any]]] = []
        self._pod_event_signal = asyncio.Event()

    def _key(self, name: str, namespace: str | None) -> Key:
        return (namespace or self.default_namespace, name)

    async def connect(self) -> None:
        return None

    async def close(self) -> None:
        return None

    # ---------- Agents ----------

    async def list_agents(self, namespace: str | None = None) -> list[AgentResponse]:
        ns = namespace or self.default_namespace
        return [a for (a_ns, _), a in self.agents.items() if ns in ("*", a_ns)]

    async def get_agent(self, name: str, namespace: str | None = None) -> AgentResponse | None:
        return self.agents.get(self._key(name, namespace))

    async def upsert_agent(
        self,
        name: str,
        spec: VoiceAgentSpec | None = None,
        namespace: str | None = None,
        *,
        mutate: Any = None,
        expected_generation: int | None = None,
    ) -> AgentResponse:
        from voiceplane_gateway.k8s_client import AgentNotFoundError, AgentSpecConflictError

        key = self._key(name, namespace)
        existing = self.agents.get(key)
        if existing is not None:
            if expected_generation is not None and existing.generation != expected_generation:
                raise AgentSpecConflictError(f"VoiceAgent {key[0]}/{name} changed since read")
            if mutate is not None:
                spec = mutate(existing.spec.model_copy(deep=True))
        elif spec is None:
            raise AgentNotFoundError(f"VoiceAgent {key[0]}/{name} not found")
        assert spec is not None
        generation = (existing.generation or 0) + 1 if existing is not None else 1
        resp = AgentResponse(
            name=name,
            namespace=key[0],
            revision=compute_revision(spec),
            phase="Ready",
            spec=spec,
            counts=PoolCounts(),
            generation=generation,
        )
        self.agents[key] = resp
        return resp

    async def scale_agent(
        self, name: str, min_agents: int, max_agents: int, namespace: str | None = None
    ) -> AgentResponse | None:
        agent = self.agents.get(self._key(name, namespace))
        if agent is None:
            return None
        spec = agent.spec.model_copy(deep=True)
        spec.scaling.minAgents = min_agents
        spec.scaling.maxAgents = max_agents
        return await self.upsert_agent(name, spec, namespace=agent.namespace)

    async def delete_agent(self, name: str, namespace: str | None = None) -> bool:
        key = self._key(name, namespace)
        if self.agents.pop(key, None) is None:
            return False
        await self.delete_agent_code_configmap(name, namespace=key[0])
        return True

    async def get_agent_uid(self, name: str, namespace: str | None = None) -> str | None:
        ns, agent = self._key(name, namespace)
        return f"uid-{ns}-{agent}" if (ns, agent) in self.agents else None

    # ---------- Managed bot.py ConfigMaps ----------

    async def upsert_agent_code_configmap(
        self,
        agent_name: str,
        code: str,
        namespace: str | None = None,
        owner_uid: str | None = None,
        cm_name_override: str | None = None,
    ) -> str:
        cm_name = cm_name_override or self.code_configmap_name(agent_name)
        key = self._key(cm_name, namespace)
        self.configmaps[key] = code
        if owner_uid:
            self.configmap_owners[key] = owner_uid
        return cm_name

    async def attach_code_configmap_owner(
        self,
        agent_name: str,
        owner_uid: str,
        namespace: str | None = None,
        cm_name_override: str | None = None,
    ) -> None:
        key = self._key(cm_name_override or self.code_configmap_name(agent_name), namespace)
        if key in self.configmaps:
            self.configmap_owners[key] = owner_uid

    async def get_agent_code(
        self, agent_name: str, namespace: str | None = None, cm_name_override: str | None = None
    ) -> tuple[str, str] | None:
        cm_name = cm_name_override or self.code_configmap_name(agent_name)
        code = self.configmaps.get(self._key(cm_name, namespace))
        return (cm_name, code) if code is not None else None

    async def delete_agent_code_configmap(
        self, agent_name: str, namespace: str | None = None, cm_name_override: str | None = None
    ) -> bool:
        key = self._key(cm_name_override or self.code_configmap_name(agent_name), namespace)
        self.configmap_owners.pop(key, None)
        return self.configmaps.pop(key, None) is not None

    # ---------- Pods ----------

    async def list_pods(
        self, agent_name: str | None = None, namespace: str | None = None
    ) -> list[PodSummary]:
        ns = namespace or self.default_namespace
        return [
            p
            for p in self.pods.values()
            if ns in ("*", p.namespace) and (not agent_name or p.agentName == agent_name)
        ]

    # ---------- Managed pods (the warm pool) ----------

    def _emit(self, etype: str, raw: dict[str, Any]) -> None:
        self._pod_events.append((self._rv, {"type": etype, "object": copy.deepcopy(raw)}))
        signal, self._pod_event_signal = self._pod_event_signal, asyncio.Event()
        signal.set()

    def _bump(self, raw: dict[str, Any]) -> None:
        self._rv += 1
        raw["metadata"]["resourceVersion"] = str(self._rv)

    def _mirror(self, raw: dict[str, Any]) -> None:
        meta = raw["metadata"]
        labels = meta.get("labels") or {}
        status = raw.get("status") or {}
        self.pods[meta["name"]] = PodSummary(
            name=meta["name"],
            namespace=meta["namespace"],
            agentName=labels.get(LABEL_AGENT, ""),
            revision=labels.get(LABEL_REVISION, ""),
            state=labels.get(LABEL_STATE, PodState.PENDING.value),
            podIp=status.get("podIP"),
            sessionId=labels.get(LABEL_SESSION_ID),
            ready=any(
                c.get("type") == "Ready" and c.get("status") == "True"
                for c in status.get("conditions") or []
            ),
            phase=status.get("phase") or "Pending",
            createdAt="",
            terminating=bool(meta.get("deletionTimestamp")),
        )

    def add_pod(
        self,
        namespace: str,
        name: str,
        *,
        agent: str,
        revision: str,
        state: PodState = PodState.WARM,
        pod_ip: str = "10.1.0.5",
        runner_port: int = 8080,
        ready: bool = True,
        phase: str = "Running",
        session_id: str | None = None,
    ) -> dict[str, Any]:
        """Create (or replace) a managed agent pod shaped like the operator creates them."""
        labels = {
            LABEL_MANAGED_BY: MANAGED_BY_VALUE,
            LABEL_AGENT: agent,
            LABEL_REVISION: revision,
            LABEL_STATE: state.value,
        }
        if session_id:
            labels[LABEL_SESSION_ID] = session_id
        raw: dict[str, Any] = {
            "metadata": {
                "name": name,
                "namespace": namespace,
                "uid": f"uid-{namespace}-{name}",
                "labels": labels,
                "annotations": {ANNOTATION_POD_PORT: str(runner_port)},
                # As the Operator sets it; the uid matches get_agent_uid() below.
                "ownerReferences": [
                    {
                        "apiVersion": "voiceplane.io/v1",
                        "kind": "VoiceAgent",
                        "name": agent,
                        "uid": f"uid-{namespace}-{agent}",
                        "controller": True,
                        "blockOwnerDeletion": True,
                    }
                ],
            },
            "status": {
                "phase": phase,
                "podIP": pod_ip,
                "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            },
        }
        self._bump(raw)
        existed = (namespace, name) in self.raw_pods
        self.raw_pods[(namespace, name)] = raw
        self.gone_pods.discard(name)
        self._mirror(raw)
        self._emit("MODIFIED" if existed else "ADDED", raw)
        return copy.deepcopy(raw)

    def update_pod(
        self, namespace: str, name: str, mutate: Callable[[dict[str, Any]], None]
    ) -> None:
        """Change a pod out of band (kubelet status, a node drain setting deletionTimestamp...)."""
        raw = self.raw_pods[(namespace, name)]
        mutate(raw)
        self._bump(raw)
        self._mirror(raw)
        self._emit("MODIFIED", raw)

    def delete_pod(self, namespace: str, name: str) -> None:
        raw = self.raw_pods.pop((namespace, name), None)
        self.pods.pop(name, None)
        self.gone_pods.add(name)
        if raw is not None:
            self._bump(raw)
            self._emit("DELETED", raw)

    async def settle(self) -> None:
        """Let running pod caches consume the watch events emitted so far."""
        for _ in range(5):
            await asyncio.sleep(0)

    def pod_labels(self, namespace: str, name: str) -> dict[str, str]:
        return dict(self.raw_pods[(namespace, name)]["metadata"]["labels"])

    async def list_managed_pods(self) -> tuple[list[dict[str, Any]], str]:
        return [copy.deepcopy(p) for p in self.raw_pods.values()], str(self._rv)

    async def watch_managed_pods(self, resource_version: str) -> AsyncIterator[dict[str, Any]]:
        since = int(resource_version or 0)
        while True:
            signal = self._pod_event_signal
            pending = [e for rv, e in self._pod_events if rv > since]
            for event in pending:
                since = int(event["object"]["metadata"]["resourceVersion"])
                yield copy.deepcopy(event)
            if not pending:
                await signal.wait()

    async def json_patch_pod(
        self, pod_name: str, namespace: str, ops: list[dict[str, Any]]
    ) -> dict[str, Any] | None:
        key = (namespace, pod_name)
        if pod_name in self.gone_pods or key not in self.raw_pods:
            return None
        try:
            patched = jsonpatch.apply_patch(copy.deepcopy(self.raw_pods[key]), ops)
        except (jsonpatch.JsonPatchException, jsonpointer.JsonPointerException) as exc:
            # The API server's 422 for any JSON Patch error carries only a generic message
            # (the json-patch text is in details.causes), so callers must not rely on it.
            raise PodPatchRejected(
                "the server rejected our request due to an error in our request"
            ) from exc
        self._bump(patched)
        self.raw_pods[key] = patched
        labels = patched["metadata"]["labels"]
        self.patched_pods.append(
            (namespace, pod_name, PodState(labels[LABEL_STATE]), labels.get(LABEL_SESSION_ID))
        )
        self._mirror(patched)
        self._emit("MODIFIED", patched)
        return copy.deepcopy(patched)

    async def read_pod_raw(self, pod_name: str, namespace: str) -> dict[str, Any] | None:
        raw = self.raw_pods.get((namespace, pod_name))
        return copy.deepcopy(raw) if raw is not None and pod_name not in self.gone_pods else None

    async def stream_pod_logs(
        self,
        pod_name: str,
        namespace: str | None = None,
        tail_lines: int = 200,
        follow: bool = False,
    ) -> AsyncIterator[str]:
        ns = namespace or self.default_namespace
        pod = self.pods.get(pod_name)
        if pod is None or pod.namespace != ns:
            raise PermissionError(f"Pod '{pod_name}' not found")
        for line in self.pod_logs.get((ns, pod_name), [])[-tail_lines:]:
            yield line

    # ---------- Secrets ----------

    def _secret_summary(self, key: Key) -> SecretSetSummary:
        return SecretSetSummary(
            name=key[1],
            namespace=key[0],
            type=self.secret_types.get(key, "Opaque"),
            keys=sorted(self.secrets.get(key, {})),
        )

    async def list_secrets(
        self, namespace: str | None = None, *, include_external: bool = False
    ) -> list[SecretSetSummary]:
        ns = namespace or self.default_namespace
        return [self._secret_summary(k) for k in sorted(self.secrets) if ns in ("*", k[0])]

    async def upsert_secret_set(
        self, name: str, data: dict[str, str], namespace: str | None = None
    ) -> SecretSetSummary:
        key = self._key(name, namespace)
        self.secrets[key] = {**self.secrets.get(key, {}), **data}
        return self._secret_summary(key)

    async def upsert_image_pull_secret(
        self,
        name: str,
        server: str,
        username: str,
        password: str,
        email: str | None = None,
        namespace: str | None = None,
    ) -> SecretSetSummary:
        key = self._key(name, namespace)
        auth = {"username": username, "password": password, "email": email or ""}
        self.secrets[key] = {".dockerconfigjson": json.dumps({"auths": {server: auth}})}
        self.secret_types[key] = DOCKER_CONFIG_SECRET_TYPE
        return self._secret_summary(key)

    async def delete_secret(self, name: str, namespace: str | None = None) -> bool:
        key = self._key(name, namespace)
        self.secret_types.pop(key, None)
        return self.secrets.pop(key, None) is not None

    async def delete_secret_key(self, name: str, key: str, namespace: str | None = None) -> bool:
        data = self.secrets.get(self._key(name, namespace))
        if data is None or key not in data:
            return False
        del data[key]
        return True

    async def get_secret(self, name: str, namespace: str | None = None) -> SecretSetSummary | None:
        key = self._key(name, namespace)
        return self._secret_summary(key) if key in self.secrets else None

    async def get_secret_value(
        self, key: str, namespace: str | None = None, secret_name: str | None = None
    ) -> str | None:
        ns = namespace or self.default_namespace
        if secret_name:
            return self.secrets.get((ns, secret_name), {}).get(key) or None
        for (s_ns, _), data in self.secrets.items():
            if s_ns == ns and data.get(key):
                return data[key]
        return None

    async def get_secret_data(
        self, name: str, namespace: str | None = None, *, allow_external: bool = False
    ) -> dict[str, str] | None:
        key = self._key(name, namespace)
        if key not in self.secrets or self.secret_types.get(key, "Opaque") != "Opaque":
            return None
        return dict(self.secrets[key])

    async def get_secret_type(self, name: str, namespace: str) -> str | None:
        key = (namespace, name)
        if key in self.secret_types:
            return self.secret_types[key]
        return "Opaque" if key in self.secrets else None

    # ---------- Tenant namespaces ----------

    async def ensure_namespace(self, name: str) -> bool:
        if name in self.terminating_namespaces:
            from voiceplane_gateway.k8s_client import NamespaceTerminatingError

            raise NamespaceTerminatingError(f"Namespace '{name}' is still being deleted")
        created = name not in self.namespaces
        self.namespaces.add(name)
        if created:
            self.created_namespaces.add(name)
        return created

    async def delete_tenant_namespace(self, namespace: str, *, protected: set[str]) -> bool:
        """Like the real one: only namespaces this gateway created; the rest are kept."""
        if namespace in protected or namespace not in self.created_namespaces:
            return namespace not in self.namespaces and namespace not in protected
        self.namespaces.discard(namespace)
        self.created_namespaces.discard(namespace)
        await self.decommission_tenant_namespace(namespace)
        return True

    async def ensure_tenant_role_bindings(self, namespace: str, settings: Any) -> None:
        return None

    async def list_tenant_leftovers(self, namespace: str) -> list[str]:
        return (
            [f"voiceagent/{n}" for (ns, n) in self.agents if ns == namespace]
            + [f"secret/{n}" for (ns, n) in self.secrets if ns == namespace]
            + [f"configmap/{n}" for (ns, n) in self.configmaps if ns == namespace]
        )

    async def decommission_tenant_namespace(self, namespace: str) -> None:
        for ns, name in list(self.agents):
            if ns == namespace:
                await self.delete_agent(name, namespace=ns)
        for store in (self.secrets, self.secret_types, self.configmaps, self.configmap_owners):
            for key in [k for k in store if k[0] == namespace]:
                del store[key]

    async def ensure_tenant_isolation(self, namespace: str, settings: Any) -> None:
        if not self.connected:
            return
        await self.ensure_project_network_policy(
            namespace,
            gateway_namespace=settings.control_plane_namespace,
            spec=settings.parsed_agent_network_policy_spec(),
        )

    async def ensure_project_network_policy(
        self,
        namespace: str,
        gateway_namespace: str = "voiceplane-system",
        spec: dict[str, Any] | None = None,
    ) -> None:
        self.network_policies.add(namespace)


# ---------- Backing services ----------


@pytest.fixture
async def redis() -> AsyncIterator[fakeredis.aioredis.FakeRedis]:
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
async def store(tmp_path: Any) -> AsyncIterator[SessionStore]:
    """File-backed SQLite, so ``init_db`` runs the real Alembic migrations."""
    sessions = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'gateway.db'}")
    yield sessions
    await sessions.close()


@pytest.fixture
def k8s() -> InMemoryK8s:
    return InMemoryK8s()


# ---------- Gateway app and clients ----------


@pytest.fixture
def gateway_app(
    tmp_path: Any,
    redis: fakeredis.aioredis.FakeRedis,
    store: SessionStore,
    k8s: InMemoryK8s,
) -> Callable[..., FastAPI]:
    """``gateway_app(k8s_client=None, **settings) -> FastAPI`` (lifespan not started).

    Settings kwargs go to ``GatewaySettings`` unchanged, except ``recording_storage_dir``
    defaults to a temporary directory under ``tmp_path`` so test uploads stay isolated.
    ``k8s_client`` defaults to the ``k8s`` fixture.
    """

    def make(*, k8s_client: Any = None, **settings: Any) -> FastAPI:
        settings.setdefault("recording_storage_dir", str(tmp_path / "recordings"))
        return create_gateway_app(
            settings=GatewaySettings(**settings),
            redis_client=redis,
            k8s_client=k8s if k8s_client is None else k8s_client,
            session_store=store,
        )

    return make


@pytest.fixture
def hardened_gateway(
    tmp_path: Any, gateway_app: Callable[..., FastAPI], store: SessionStore
) -> Callable[..., Any]:
    """``async with hardened_gateway(**overrides) as (app, store)``: a running gateway built from
    ``gateway_profiles.hardened_kwargs(tmp_path, **overrides)`` on the ``k8s`` fixture."""
    from gateway_profiles import hardened_kwargs

    @contextlib.asynccontextmanager
    async def start(**overrides: Any) -> AsyncIterator[tuple[FastAPI, SessionStore]]:
        app = gateway_app(**hardened_kwargs(tmp_path, **overrides))
        async with app.router.lifespan_context(app):
            yield app, store

    return start


def _asgi_client(
    app: FastAPI, base_url: str = "http://test", **transport_kwargs: Any
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, **transport_kwargs), base_url=base_url
    )


@pytest.fixture
def asgi_client() -> Callable[..., httpx.AsyncClient]:
    """``asgi_client(app, base_url="http://test", **ASGITransport kwargs) -> AsyncClient``."""
    return _asgi_client


@pytest.fixture
def gateway_settings() -> dict[str, Any]:
    """Settings for the default ``app``/``client``; override this fixture per module or test."""
    return {}


@pytest.fixture
async def app(
    gateway_app: Callable[..., FastAPI], gateway_settings: dict[str, Any]
) -> AsyncIterator[FastAPI]:
    """The default gateway, built from ``gateway_settings``, with its lifespan running."""
    application = gateway_app(**gateway_settings)
    async with application.router.lifespan_context(application):
        yield application


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with _asgi_client(app) as c:
        yield c


async def _login(client: httpx.AsyncClient, email: str, password: str) -> dict[str, str]:
    resp = await client.post("/auth/login", json={"email": email, "password": password})
    assert resp.status_code == 200, resp.text
    jwt = resp.cookies.get(SECURE_SESSION_COOKIE_NAME) or resp.cookies[SESSION_COOKIE_NAME]
    return {"Authorization": f"Bearer {jwt}"}


@pytest.fixture
def login() -> Callable[[httpx.AsyncClient, str, str], Awaitable[dict[str, str]]]:
    """``await login(client, email, password)``: one successful ``/auth/login`` POST.

    The session cookie lands in ``client``'s jar as usual (``__Host-voiceplane_session``, or
    ``voiceplane_session`` with ``cookie_secure=False``); the return value is the same JWT as an
    ``Authorization: Bearer`` header for tests that authenticate by header.
    """
    return _login


@pytest.fixture
async def admin_headers(
    client: httpx.AsyncClient, gateway_settings: dict[str, Any]
) -> dict[str, str]:
    """Bearer headers for the bootstrap admin of the default ``app``."""
    return await _login(client, gateway_settings["admin_email"], gateway_settings["admin_password"])


@pytest.fixture
def register_warm_pod(k8s: InMemoryK8s) -> Callable[..., Awaitable[None]]:
    """``await register_warm_pod(namespace, agent, revision, pod, *, pod_ip, runner_port,
    current=False)``: create a WARM, Ready agent pod the way the operator leaves it.

    ``current`` is accepted for older call sites and ignored: the Gateway derives the
    revision to claim from the agent spec, so pass ``agent.revision`` for a claimable pod.
    """

    async def register(
        namespace: str,
        agent: str,
        revision: str,
        pod: str,
        *,
        pod_ip: str = "10.1.0.5",
        runner_port: int = 8080,
        current: bool = False,
    ) -> None:
        del current
        k8s.add_pod(
            namespace, pod, agent=agent, revision=revision, pod_ip=pod_ip, runner_port=runner_port
        )
        # Let the running Gateway's pod cache (if any) see the new pod.
        for _ in range(3):
            await asyncio.sleep(0)

    return register


@pytest.fixture
async def make_pool(k8s: InMemoryK8s) -> AsyncIterator[Callable[..., Awaitable[Any]]]:
    """``await make_pool(**PoolManager kwargs)``: a PoolManager over ``k8s`` whose pod cache
    is running (list+watch) and synced. Call ``await k8s.settle()`` after changing pods."""
    from voiceplane_gateway.pod_cache import PodCache
    from voiceplane_gateway.pool_manager import PoolManager

    tasks: list[asyncio.Task[None]] = []

    async def make(**kwargs: Any) -> PoolManager:
        cache = PodCache(k8s)
        tasks.append(asyncio.create_task(cache.run()))
        assert await cache.wait_synced(5.0)
        return PoolManager(k8s, cache, **kwargs)

    yield make
    for task in tasks:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


# ---------- Live uvicorn servers ----------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def free_port() -> int:
    """A currently unused localhost TCP port (for apps that must know their port up front)."""
    return _free_port()


@pytest.fixture
def live_server(
    redis: fakeredis.aioredis.FakeRedis, store: SessionStore
) -> Iterator[Callable[..., int]]:
    """``live_server(app, port=None) -> port``: serve ``app`` with uvicorn on a thread.

    Servers stop at teardown, before ``redis`` and ``store`` close.
    """
    servers: list[tuple[uvicorn.Server, threading.Thread]] = []

    def start(app: FastAPI, port: int | None = None, *, host: str = "127.0.0.1") -> int:
        port = port or _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="error"))
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        servers.append((server, thread))
        deadline = time.time() + 10.0
        while not server.started and time.time() < deadline:
            time.sleep(0.05)
        return port

    yield start
    for server, thread in reversed(servers):
        server.should_exit = True
        thread.join(timeout=5.0)


# --- PostgreSQL backend (testcontainers) -------------------------------------------------------
# Tests that need the production dialect (SKIP LOCKED, unique-index races, Postgres migrations)
# use ``postgres_url`` or the ``db_url`` fixture parametrized over SQLite and Postgres.
# ``VOICEPLANE_TEST_POSTGRES_URL`` points at an existing server instead of starting a container;
# ``VOICEPLANE_REQUIRE_POSTGRES=1`` (set in CI) turns "Docker unavailable" into a failure.
_POSTGRES_IMAGE = "postgres:16-alpine"


@pytest.fixture(scope="session")
def postgres_server_url() -> Iterator[str]:
    import os

    explicit = os.environ.get("VOICEPLANE_TEST_POSTGRES_URL", "").strip()
    if explicit:
        yield explicit
        return
    try:
        from testcontainers.community.postgres import PostgresContainer

        container = PostgresContainer(_POSTGRES_IMAGE, driver="asyncpg")
        container.start()
    except Exception as exc:  # Docker missing/unreachable, image pull refused, ...
        if os.environ.get("VOICEPLANE_REQUIRE_POSTGRES") == "1":
            pytest.fail(f"PostgreSQL test container could not start: {exc}")
        pytest.skip(f"PostgreSQL test container unavailable: {exc}")
    try:
        yield container.get_connection_url()
    finally:
        container.stop()


async def _fresh_postgres_database(server_url: str) -> tuple[str, Callable[[], Awaitable[None]]]:
    """Create an empty database on ``server_url``; return its URL and an async dropper."""
    import uuid

    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine

    name = f"vp_test_{uuid.uuid4().hex[:12]}"
    admin = create_async_engine(server_url, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    await admin.dispose()

    async def drop() -> None:
        eng = create_async_engine(server_url, isolation_level="AUTOCOMMIT")
        async with eng.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await eng.dispose()

    return make_url(server_url).set(database=name).render_as_string(hide_password=False), drop


@pytest.fixture
async def postgres_url(postgres_server_url: str) -> AsyncIterator[str]:
    url, drop = await _fresh_postgres_database(postgres_server_url)
    try:
        yield url
    finally:
        await drop()


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
async def db_url(request: pytest.FixtureRequest, tmp_path: Path) -> AsyncIterator[str]:
    """A file-backed database URL shared by several ``SessionStore`` "replicas"."""
    if request.param == "sqlite":
        yield f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}"
        return
    url, drop = await _fresh_postgres_database(request.getfixturevalue("postgres_server_url"))
    try:
        yield url
    finally:
        await drop()
