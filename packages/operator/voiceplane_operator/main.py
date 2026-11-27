"""Kopf entrypoint for the Voiceplane Operator."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import time
from typing import Annotated, Any

import kopf
from kubernetes_asyncio import client, config
from kubernetes_asyncio.client.exceptions import ApiException
from prometheus_client import Gauge, start_http_server
from pydantic import BeforeValidator, Field
from pydantic_settings import BaseSettings, NoDecode
from redis.asyncio import Redis
from voiceplane_common.constants import (
    AGENT_NETWORK_POLICY_NAME,
    ANNOTATION_DRAIN_STARTED_AT,
    CRD_GROUP,
    CRD_KIND,
    CRD_PLURAL,
    CRD_VERSION,
    DEFAULT_SYSTEM_NAMESPACE,
    LABEL_AGENT,
    LABEL_MANAGED_BY,
    LABEL_STATE,
    MANAGED_BY_VALUE,
    RESERVED_SYSTEM_NAMESPACES,
    PodState,
)
from voiceplane_common.crd import VoiceAgentSpec, build_canary_pod_spec, compute_revision
from voiceplane_common.k8s import ignore_404
from voiceplane_common.state import DEMAND_CHANNEL

from voiceplane_operator.host_network import HostNetworkPolicySync, parse_skeletons
from voiceplane_operator.leader import LeaseLeaderElector
from voiceplane_operator.pod_builder import PodSpecRejected, build_agent_pod_manifest
from voiceplane_operator.reconciler import PodSnapshot, plan_reconciliation
from voiceplane_operator.redis_sync import OperatorRedisSync

logger = logging.getLogger("voiceplane_operator")

POOL_GAUGE = Gauge(
    "voiceplane_operator_pool_pods",
    "Number of Voiceplane agent pods by agent and state",
    ["namespace", "agent", "state"],
)

_core_v1: client.CoreV1Api | None = None
_custom_api: client.CustomObjectsApi | None = None
_redis: Redis | None = None
_redis_sync: OperatorRedisSync | None = None
_demand_task: asyncio.Task[Any] | None = None
_leader_elector: LeaseLeaderElector | None = None
_networking_v1: client.NetworkingV1Api | None = None
_host_network: HostNetworkPolicySync | None = None
_host_network_task: asyncio.Task[Any] | None = None

# Per-(namespace, agent) serialization locks to prevent concurrent reconciles from overshooting
# maxAgents, plus last-patched status cache to skip no-op K8s API status PATCHes.
_reconcile_locks: dict[tuple[str, str], asyncio.Lock] = {}
_last_patched_status: dict[tuple[str, str], dict[str, Any]] = {}


def _is_active_leader() -> bool:
    return _leader_elector is None or _leader_elector.is_leader


def _agent_lock(namespace: str, name: str) -> asyncio.Lock:
    key = (namespace, name)
    lock = _reconcile_locks.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _reconcile_locks[key] = lock
    return lock


def _env_true(value: Any) -> Any:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "1", "yes")


def _split_csv(value: Any) -> Any:
    if isinstance(value, str):
        return [v.strip() for v in value.split(",") if v.strip()]
    return value


_INVALID_POLICY_JSON = object()


def _json_or_none(value: Any) -> Any:
    # Unset/empty means "no expected policy"; non-empty invalid JSON fails closed at startup.
    if not isinstance(value, str):
        return value
    stripped = value.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        return parsed if isinstance(parsed, dict) else _INVALID_POLICY_JSON
    except ValueError:
        return _INVALID_POLICY_JSON


_EnvBool = Annotated[bool, BeforeValidator(_env_true)]
_CsvList = Annotated[list[str], NoDecode, BeforeValidator(_split_csv)]
_CsvSet = Annotated[frozenset[str], NoDecode, BeforeValidator(_split_csv)]


class OperatorConfig(BaseSettings):
    """Operator configuration, read from the environment variables set by the Helm chart."""

    redis_url: str = Field("redis://localhost:6379/0", validation_alias="REDIS_URL")
    # Kept out of the URL; credentials embedded in REDIS_URL take precedence when both are given.
    redis_username: str = Field("", validation_alias="REDIS_USERNAME")
    redis_password: str = Field("", validation_alias="REDIS_PASSWORD")
    metrics_port: int = Field(9090, validation_alias="OPERATOR_METRICS_PORT")
    operator_namespace: str = Field(DEFAULT_SYSTEM_NAMESPACE, validation_alias="POD_NAMESPACE")
    leader_election: _EnvBool = Field(False, validation_alias="ENABLE_LEADER_ELECTION")
    leader_lease_name: str = Field(
        "voiceplane-operator-leader", validation_alias="LEADER_LEASE_NAME"
    )
    internal_auth_secret: str | None = Field(
        None, validation_alias="VOICEPLANE_INTERNAL_AUTH_SECRET"
    )
    default_otlp_endpoint: str | None = Field(None, validation_alias="DEFAULT_OTLP_ENDPOINT")
    default_image_registry: Annotated[str | None, BeforeValidator(lambda v: v or None)] = Field(
        None, validation_alias="VOICEPLANE_DEFAULT_IMAGE_REGISTRY"
    )
    default_image_pull_secrets: _CsvList = Field(
        default_factory=list, validation_alias="VOICEPLANE_DEFAULT_IMAGE_PULL_SECRETS"
    )
    # Platform-admin allowlists for tenant-controlled pod fields (M2, L13). Empty = none allowed.
    allowed_service_accounts: _CsvSet = Field(
        frozenset(), validation_alias="VOICEPLANE_ALLOWED_AGENT_SERVICE_ACCOUNTS"
    )
    allowed_toleration_keys: _CsvSet = Field(
        frozenset(), validation_alias="VOICEPLANE_ALLOWED_TOLERATION_KEYS"
    )
    allowed_node_selector_keys: _CsvSet = Field(
        frozenset(), validation_alias="VOICEPLANE_ALLOWED_NODE_SELECTOR_KEYS"
    )
    force_image_pull_always: _EnvBool = Field(
        True, validation_alias="VOICEPLANE_FORCE_IMAGE_PULL_ALWAYS"
    )
    # H7: never start tenant pods in a namespace without the isolation NetworkPolicy.
    require_network_policy: _EnvBool = Field(
        True, validation_alias="VOICEPLANE_REQUIRE_NETWORK_POLICY"
    )
    # E4: the isolation policy the platform applies (same JSON the gateway gets). When set, the
    # operator checks the live policy still enforces it, not only that a policy of that name
    # exists.
    expected_policy_spec: Annotated[Any, NoDecode, BeforeValidator(_json_or_none)] = Field(
        None, validation_alias="VOICEPLANE_AGENT_NETWORK_POLICY_SPEC_JSON"
    )
    # Rule skeletons of the node-address policies for host-network LiveKit/SIP (unset: the
    # operator neither discovers nor cleans up; {}: it only removes the ones it created).
    host_network_policies: Annotated[Any, NoDecode, BeforeValidator(parse_skeletons)] = Field(
        None, validation_alias="VOICEPLANE_HOST_NETWORK_POLICIES_JSON"
    )
    host_network_resync_seconds: float = Field(
        15.0, validation_alias="VOICEPLANE_HOST_NETWORK_RESYNC_SECONDS"
    )
    operator_deployment: str | None = Field(None, validation_alias="VOICEPLANE_OPERATOR_DEPLOYMENT")


operator_config = OperatorConfig()

# Rule lists whose absence means "nothing allowed": the live policy may not add any.
_POLICY_ALLOW_LISTS = frozenset({"ingress", "egress", "from", "to"})
# Selector dicts whose extra keys (e.g. matchExpressions) can narrow a NetworkPolicy to 0 pods.
_STRICT_SELECTOR_KEYS = frozenset(
    {"podSelector", "namespaceSelector", "matchLabels", "matchExpressions"}
)


def policy_spec_enforces(expected: Any, actual: Any, key: str | None = None) -> bool:
    """True if the live NetworkPolicy spec ``actual`` is at least as strict as ``expected``.

    Every expected field must be present with the same value (the API server may add defaults
    such as ``protocol: TCP``, which are tolerated as extra keys). Selector objects are matched
    strictly so extra ``matchExpressions``/``matchLabels`` cannot narrow a policy to zero pods.
    Allow-lists must match element-for-element (order-independent), and the live policy may not
    add an allow-list the platform omitted.
    """
    if isinstance(expected, dict):
        if not isinstance(actual, dict):
            return False
        strict_dict = key in _STRICT_SELECTOR_KEYS
        if strict_dict:
            for k, v in actual.items():
                if v not in (None, [], {}) and k not in expected:
                    return False
        for k, v in expected.items():
            if v is None or v == [] or v == {}:
                # The API server drops empty lists/maps; an empty expected allow-list or selector
                # still forbids a non-empty live one.
                if (k in _POLICY_ALLOW_LISTS or k in _STRICT_SELECTOR_KEYS) and actual.get(k):
                    return False
                continue
            if k not in actual or not policy_spec_enforces(v, actual[k], k):
                return False
        return all(
            not actual.get(k) for k in _POLICY_ALLOW_LISTS if k in actual and k not in expected
        )
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(expected) != len(actual):
            return False
        # Order-independent 1-to-1 matching so API server/webhook reordering does not false-fail.
        used: set[int] = set()
        for e in expected:
            matched = False
            for idx, a in enumerate(actual):
                if idx not in used and policy_spec_enforces(e, a, key):
                    used.add(idx)
                    matched = True
                    break
            if not matched:
                return False
        return True
    return expected == actual


async def _init_clients() -> None:
    global _core_v1, _custom_api, _redis, _redis_sync, _networking_v1
    try:
        config.load_incluster_config()
    except config.ConfigException:
        await config.load_kube_config()

    _core_v1 = client.CoreV1Api()
    _custom_api = client.CustomObjectsApi()
    _networking_v1 = client.NetworkingV1Api()

    _redis = Redis.from_url(
        operator_config.redis_url,
        decode_responses=True,
        username=operator_config.redis_username or None,
        password=operator_config.redis_password or None,
    )
    _redis_sync = OperatorRedisSync(_redis)


def _format_api_error(exc: ApiException) -> str:
    if exc.body:
        try:
            parsed = json.loads(exc.body)
            if isinstance(parsed, dict) and parsed.get("message"):
                return str(parsed["message"])
        except ValueError:
            return str(exc.body).strip()
    return f"{exc.status} {exc.reason}".strip() if exc.status else str(exc)


async def _mark_pod_draining(namespace: str, pod_name: str, now: float) -> None:
    assert _core_v1 is not None
    with ignore_404():
        await _core_v1.patch_namespaced_pod(
            name=pod_name,
            namespace=namespace,
            body={
                "metadata": {
                    "labels": {LABEL_STATE: PodState.DRAINING.value},
                    "annotations": {
                        ANNOTATION_DRAIN_STARTED_AT: str(now),
                        "cluster-autoscaler.kubernetes.io/safe-to-evict": "false",
                    },
                }
            },
        )


async def reconcile_agent(
    name: str,
    namespace: str,
    spec_dict: dict[str, Any],
    uid: str | None = None,
) -> dict[str, Any] | None:
    """Execute one full reconciliation cycle for a VoiceAgent."""
    if _leader_elector is not None and not _leader_elector.is_leader:
        return None
    if namespace in RESERVED_SYSTEM_NAMESPACES or namespace == operator_config.operator_namespace:
        logger.error(
            "Refusing to reconcile VoiceAgent '%s' in reserved control-plane namespace '%s'",
            name,
            namespace,
        )
        return {
            "phase": "Rejected",
            "message": f"Reserved system namespace '{namespace}' is not permitted for agent pods",
        }
    assert _core_v1 is not None and _redis_sync is not None

    spec = VoiceAgentSpec.model_validate(spec_dict)
    pod_list = await _core_v1.list_namespaced_pod(
        namespace=namespace,
        label_selector=f"{LABEL_AGENT}={name},{LABEL_MANAGED_BY}={MANAGED_BY_VALUE}",
    )
    # L4: labels are not ownership. Only pods whose ownerReference points at THIS
    # VoiceAgent (by uid) are managed; a look-alike labelled pod is ignored entirely.
    owned = [p for p in pod_list.items if _is_owned_by(p, uid)]
    snapshots = [PodSnapshot.from_k8s_pod(p.to_dict()) for p in owned]
    snapshot_by_name = {s.name: s for s in snapshots}

    current_rev = compute_revision(spec)
    canary_rev = (
        spec.canary.revision
        if spec.canary is not None
        and spec.canary.weight > 0
        and spec.canary.revision != current_rev
        else None
    )
    demand = await _redis_sync.get_demand(namespace, name)
    stable_demand = await _redis_sync.get_revision_demand(namespace, name, current_rev)
    canary_demand = (
        await _redis_sync.get_revision_demand(namespace, name, canary_rev) if canary_rev else 0
    )

    now = time.time()
    plan = plan_reconciliation(
        spec=spec,
        pods=snapshots,
        now=now,
        demand=demand,
        stable_demand=stable_demand,
        canary_demand=canary_demand,
    )

    await _redis_sync.set_current_revision(namespace, name, plan.current_revision)
    await _redis_sync.set_canary_revision(namespace, name, plan.canary_revision)

    valid_revs = {plan.current_revision}
    if plan.canary_revision:
        valid_revs.add(plan.canary_revision)

    # Remove stale pods from Redis warm set BEFORE deleting from K8s
    for pod_name, rev in plan.pods_to_remove_warm_redis:
        await _redis_sync.remove_warm_pod(namespace, name, rev, pod_name)

    # Mark old-revision active pods as DRAINING (never kill active calls!)
    for pod_name in plan.pods_to_mark_draining:
        await _mark_pod_draining(namespace, pod_name, now)
        logger.info("Marked old-revision active pod %s/%s as DRAINING", namespace, pod_name)

    # Promote newly ready pending pods to WARM and publish cold-start wakeup
    for pod in plan.pods_to_mark_warm:
        if pod.pod_ip:
            registered = await _redis_sync.register_warm_pod(
                namespace=namespace,
                agent=name,
                revision=pod.revision,
                pod_name=pod.name,
                pod_ip=pod.pod_ip,
                runner_port=pod.runner_port,
                publish_ready=True,
            )
            if not registered:
                continue
        with ignore_404():
            await _core_v1.patch_namespaced_pod(
                name=pod.name,
                namespace=namespace,
                body={"metadata": {"labels": {LABEL_STATE: PodState.WARM.value}}},
            )
            logger.info("Promoted pod %s/%s to WARM (ip=%s)", namespace, pod.name, pod.pod_ip)

    # Keep existing warm pods synchronized in Redis (self-healing)
    for pod in plan.pods_to_sync_warm_redis:
        if pod.pod_ip:
            await _redis_sync.register_warm_pod(
                namespace=namespace,
                agent=name,
                revision=pod.revision,
                pod_name=pod.name,
                pod_ip=pod.pod_ip,
                runner_port=pod.runner_port,
                publish_ready=False,
            )

    live_active_or_draining: set[str] = {
        s.name
        for s in snapshots
        if not s.deleting
        and s.phase not in ("Succeeded", "Failed")
        and s.state in (PodState.ACTIVE, PodState.DRAINING)
        and s.name not in plan.pods_to_delete_unconditional
    }
    deleted_pods: set[str] = set()

    # Delete terminated / failed / old-warm / excess pods (checking Redis claims first!)
    for pod_name in plan.pods_to_delete:
        if pod_name not in plan.pods_to_delete_unconditional and await _redis_sync.is_pod_claimed(
            namespace, name, pod_name
        ):
            live_active_or_draining.add(pod_name)
            snap = snapshot_by_name.get(pod_name)
            if snap is not None and snap.revision not in valid_revs:
                await _mark_pod_draining(namespace, pod_name, now)
                logger.info(
                    "Pod %s/%s was claimed concurrently; marked DRAINING instead of deleting",
                    namespace,
                    pod_name,
                )
            else:
                logger.info(
                    "Skipping scale-down delete of %s/%s: concurrently claimed by Gateway",
                    namespace,
                    pod_name,
                )
            continue

        with ignore_404():
            await _core_v1.delete_namespaced_pod(name=pod_name, namespace=namespace)
            deleted_pods.add(pod_name)
            logger.info("Deleted pod %s/%s", namespace, pod_name)

    evicted_active = await _redis_sync.reconcile_active_set(
        namespace=namespace,
        agent=name,
        live_active_or_draining_pods=live_active_or_draining,
        now=now,
        live_pod_snapshots=snapshots,
        session_ttl_seconds=spec.session.maxDurationSeconds + 120,
    )
    if evicted_active:
        logger.info(
            "Evicted stale active_set entries for %s/%s: %s", namespace, name, evicted_active
        )

    # Spawn new pre-warmed pods to satisfy minAgents + demand (stable + canary tracks)
    if (plan.pods_to_create or plan.canary_pods_to_create) and _host_network is not None:
        # A new tenant namespace gets its node-address policy before its first agent pod, not
        # one resync later (the agent could not reach a host-network LiveKit/SIP until then).
        try:
            await _host_network.ensure_tenant_namespace(namespace)
        except Exception as exc:
            logger.warning("Could not apply host-network NetworkPolicy in %s: %s", namespace, exc)
    if (plan.pods_to_create or plan.canary_pods_to_create) and not await _namespace_isolated(
        namespace
    ):
        logger.error(
            "Refusing to create pods for %s/%s: NetworkPolicy '%s' is missing",
            namespace,
            name,
            AGENT_NETWORK_POLICY_NAME,
        )
        return {
            "currentRevision": plan.current_revision,
            "canaryRevision": plan.canary_revision,
            "phase": "Blocked",
            "counts": plan.counts.model_dump(),
            "message": (
                f"Namespace '{namespace}' has no '{AGENT_NETWORK_POLICY_NAME}' NetworkPolicy; "
                "agent pods are not started without network isolation"
            ),
        }

    create_batches: list[tuple[int, str, VoiceAgentSpec]] = [
        (plan.pods_to_create, plan.current_revision, spec)
    ]
    if plan.canary_pods_to_create and plan.canary_revision:
        create_batches.append(
            (plan.canary_pods_to_create, plan.canary_revision, build_canary_pod_spec(spec))
        )

    create_error: str | None = None
    created_count = 0
    total_planned_creates = plan.pods_to_create + plan.canary_pods_to_create
    for count, rev, pod_spec in create_batches:
        if create_error is not None:
            break
        for _ in range(count):
            if not uid:
                break
            try:
                manifest = build_agent_pod_manifest(
                    agent_name=name,
                    namespace=namespace,
                    revision=rev,
                    spec=pod_spec,
                    owner_uid=uid,
                    default_otlp_endpoint=operator_config.default_otlp_endpoint,
                    internal_auth_secret=operator_config.internal_auth_secret,
                    default_image_registry=operator_config.default_image_registry,
                    default_image_pull_secrets=operator_config.default_image_pull_secrets,
                    allowed_service_accounts=operator_config.allowed_service_accounts,
                    allowed_toleration_keys=operator_config.allowed_toleration_keys,
                    allowed_node_selector_keys=operator_config.allowed_node_selector_keys,
                    force_image_pull_always=operator_config.force_image_pull_always,
                )
            except PodSpecRejected as exc:
                logger.error("Rejected VoiceAgent %s/%s: %s", namespace, name, exc)
                return {
                    "currentRevision": plan.current_revision,
                    "canaryRevision": plan.canary_revision,
                    "phase": "Rejected",
                    "counts": plan.counts.model_dump(),
                    "message": str(exc),
                }
            try:
                await _core_v1.create_namespaced_pod(namespace=namespace, body=manifest)
                created_count += 1
                logger.info(
                    "Created pre-warm pod %s/%s (rev=%s)",
                    namespace,
                    manifest["metadata"]["name"],
                    rev,
                )
            except ApiException as exc:
                err_detail = _format_api_error(exc)
                create_error = f"Failed to create pod: {err_detail}"
                logger.warning(
                    "Failed to create pod for %s/%s (rev=%s): %s",
                    namespace,
                    name,
                    rev,
                    err_detail,
                )
                break

    if create_error is not None and uid:
        uncreated = max(0, total_planned_creates - created_count)
        plan.counts.pending = max(0, plan.counts.pending - uncreated)
        plan.counts.total = max(0, plan.counts.total - uncreated)

    # Update Prometheus gauges
    for state_name in ("pending", "warm", "active", "draining"):
        POOL_GAUGE.labels(namespace=namespace, agent=name, state=state_name).set(
            getattr(plan.counts, state_name)
        )

    waiting_error: str | None = None
    for snap in snapshots:
        if (
            not snap.deleting
            and snap.name not in deleted_pods
            and snap.state == PodState.PENDING
            and snap.waiting_reason
        ):
            waiting_error = f"Pod {snap.name}: {snap.waiting_reason} ({snap.waiting_message})"
            break

    status_message = create_error or waiting_error
    status_phase = "Degraded" if status_message else plan.phase

    status_out: dict[str, Any] = {
        "currentRevision": plan.current_revision,
        "canaryRevision": plan.canary_revision,
        "phase": status_phase,
        "counts": plan.counts.model_dump(),
        "message": status_message,
    }
    return status_out


def _is_owned_by(pod: Any, uid: str | None) -> bool:
    if not uid:
        return False
    refs = getattr(pod.metadata, "owner_references", None) or []
    return any(
        getattr(ref, "uid", None) == uid and getattr(ref, "kind", None) == CRD_KIND
        for ref in refs
    )


async def _namespace_isolated(namespace: str) -> bool:
    if not operator_config.require_network_policy:
        return True
    if _networking_v1 is None:
        return False
    try:
        policy = await _networking_v1.read_namespaced_network_policy(
            name=AGENT_NETWORK_POLICY_NAME, namespace=namespace
        )
        if operator_config.expected_policy_spec is _INVALID_POLICY_JSON:
            logger.error(
                "VOICEPLANE_AGENT_NETWORK_POLICY_SPEC_JSON is invalid JSON; failing closed"
            )
            return False
        if operator_config.expected_policy_spec is None:
            return True
        actual = _networking_v1.api_client.sanitize_for_serialization(policy.spec)
        if not policy_spec_enforces(operator_config.expected_policy_spec, actual):
            logger.warning(
                "NetworkPolicy %s in %s no longer matches the platform isolation policy",
                AGENT_NETWORK_POLICY_NAME,
                namespace,
            )
            return False
        return True
    except ApiException as exc:
        if exc.status != 404:
            logger.warning("Could not verify NetworkPolicy in %s: %s", namespace, exc)
        return False


async def _demand_listener_loop() -> None:
    """Listen to Redis cold-start demand notifications with reconnect backoff on disconnects."""
    assert _redis is not None and _custom_api is not None
    backoff = 0.5
    while True:
        pubsub = _redis.pubsub()
        try:
            await pubsub.subscribe(DEMAND_CHANNEL)
            logger.info("Subscribed to Redis cold-start demand channel")
            backoff = 0.5
            async for message in pubsub.listen():
                if message.get("type") != "message":
                    continue
                if not _is_active_leader():
                    continue
                try:
                    payload = json.loads(message["data"])
                    await _reconcile_by_name(payload["agent"], payload["namespace"])
                except Exception:
                    logger.exception("Error processing cold-start demand wakeup")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning(
                "Redis cold-start demand listener disconnected; retrying in %.1fs",
                backoff,
                exc_info=True,
            )
            jitter = secrets.SystemRandom().uniform(0.0, backoff * 0.25)
            await asyncio.sleep(backoff + jitter)
            backoff = min(backoff * 2.0, 30.0)
        finally:
            with contextlib.suppress(Exception):
                await pubsub.unsubscribe(DEMAND_CHANNEL)
            with contextlib.suppress(Exception):
                await pubsub.aclose()


async def _reconcile_and_patch(
    name: str, namespace: str, spec: dict[str, Any], uid: str | None
) -> None:
    if not _is_active_leader():
        return
    async with _agent_lock(namespace, name):
        status = await reconcile_agent(name=name, namespace=namespace, spec_dict=spec, uid=uid)
        if status is not None:
            key = (namespace, name)
            if _last_patched_status.get(key) != status:
                await _patch_crd_status(namespace, name, status)
                _last_patched_status[key] = status


async def _reconcile_by_name(name: str, namespace: str) -> None:
    """Fetch the VoiceAgent and reconcile it (for triggers that only carry its name)."""
    if not _is_active_leader():
        return
    assert _custom_api is not None
    crd = await _custom_api.get_namespaced_custom_object(
        group=CRD_GROUP, version=CRD_VERSION, namespace=namespace, plural=CRD_PLURAL, name=name
    )
    await _reconcile_and_patch(name, namespace, crd["spec"], crd["metadata"].get("uid"))


async def _patch_crd_status(namespace: str, name: str, status: dict[str, Any]) -> None:
    assert _custom_api is not None
    try:
        await _custom_api.patch_namespaced_custom_object_status(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural=CRD_PLURAL,
            name=name,
            body={"status": status},
            _content_type="application/merge-patch+json",
        )
    except ApiException as exc:
        if exc.status != 404:
            logger.warning("Failed to patch CRD status for %s/%s: %s", namespace, name, exc)


@kopf.on.startup()
async def on_startup(settings: kopf.OperatorSettings, **_kwargs: Any) -> None:
    global _demand_task, _leader_elector, _host_network, _host_network_task
    settings.posting.level = logging.WARNING
    settings.watching.connect_timeout = 30
    settings.watching.server_timeout = 60

    if not operator_config.internal_auth_secret:
        # M3/C1: without the master secret pods would get no command keys and every runner
        # would refuse activation; fail loudly instead of running half-configured.
        raise kopf.PermanentError("VOICEPLANE_INTERNAL_AUTH_SECRET is required")
    if operator_config.expected_policy_spec is _INVALID_POLICY_JSON:
        raise kopf.PermanentError("VOICEPLANE_AGENT_NETWORK_POLICY_SPEC_JSON is invalid JSON")

    start_http_server(operator_config.metrics_port)
    logger.info("Operator Prometheus metrics listening on :%d", operator_config.metrics_port)

    await _init_clients()
    if operator_config.leader_election:
        _leader_elector = LeaseLeaderElector(
            namespace=operator_config.operator_namespace,
            lease_name=operator_config.leader_lease_name,
        )
        await _leader_elector.start()
    _demand_task = asyncio.create_task(_demand_listener_loop(), name="redis-demand-listener")
    if operator_config.host_network_policies is not None:
        _host_network = HostNetworkPolicySync(
            skeletons=operator_config.host_network_policies,
            release_namespace=operator_config.operator_namespace,
            operator_deployment=operator_config.operator_deployment,
            is_leader=_is_active_leader,
            resync_seconds=operator_config.host_network_resync_seconds,
        )
        _host_network_task = asyncio.create_task(
            _host_network.run(), name="host-network-policies"
        )


@kopf.on.cleanup()
async def on_cleanup(**_kwargs: Any) -> None:
    for task in (_demand_task, _host_network_task):
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    if _host_network is not None:
        await _host_network.close()
    if _leader_elector is not None:
        await _leader_elector.stop()
    if _redis is not None:
        await _redis.aclose()
    for api_obj in (_core_v1, _custom_api, _networking_v1):
        if api_obj is not None and hasattr(api_obj, "api_client"):
            with contextlib.suppress(Exception):
                await api_obj.api_client.close()


@kopf.on.create(CRD_GROUP, CRD_VERSION, CRD_PLURAL)
@kopf.on.update(CRD_GROUP, CRD_VERSION, CRD_PLURAL)
@kopf.on.resume(CRD_GROUP, CRD_VERSION, CRD_PLURAL)
async def on_agent_change(
    name: str, namespace: str, spec: dict[str, Any], uid: str, **_kwargs: Any
) -> None:
    await _reconcile_and_patch(name, namespace, spec, uid)


@kopf.timer(CRD_GROUP, CRD_VERSION, CRD_PLURAL, interval=15.0)
async def on_agent_timer(
    name: str, namespace: str, spec: dict[str, Any], uid: str, **_kwargs: Any
) -> None:
    await _reconcile_and_patch(name, namespace, spec, uid)


@kopf.on.delete(CRD_GROUP, CRD_VERSION, CRD_PLURAL, optional=True)
async def on_agent_delete(
    name: str, namespace: str, status: dict[str, Any], **_kwargs: Any
) -> None:
    key = (namespace, name)
    _last_patched_status.pop(key, None)
    _reconcile_locks.pop(key, None)
    for state_name in ("pending", "warm", "active", "draining"):
        with contextlib.suppress(KeyError):
            POOL_GAUGE.remove(namespace, name, state_name)
    if not _is_active_leader():
        return
    if _redis_sync is not None:
        st = status or {}
        await _redis_sync.cleanup_agent(
            namespace,
            name,
            st.get("currentRevision", ""),
            st.get("canaryRevision"),
        )


@kopf.on.event("", "v1", "pods", labels={LABEL_MANAGED_BY: MANAGED_BY_VALUE})
async def on_pod_event(
    meta: dict[str, Any], namespace: str, **_kwargs: Any
) -> None:
    """Immediately reconcile the owning VoiceAgent whenever a managed pod changes state."""
    if not _is_active_leader():
        return
    agent_name = (meta.get("labels") or {}).get(LABEL_AGENT)
    if not agent_name or _custom_api is None:
        return
    try:
        await _reconcile_by_name(agent_name, namespace)
    except ApiException as exc:
        if exc.status != 404:
            logger.warning("Pod event reconcile failed for %s/%s: %s", namespace, agent_name, exc)
