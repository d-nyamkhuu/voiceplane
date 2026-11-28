"""Kopf entrypoint for the Voiceplane Operator."""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import math
import secrets
import time
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Annotated, Any

import aiohttp
import kopf
from kubernetes_asyncio import client, config
from kubernetes_asyncio.client.exceptions import ApiException
from prometheus_client import Gauge, start_http_server
from pydantic import BeforeValidator, Field, ValidationError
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
    ReusePolicy,
)
from voiceplane_common.crd import (
    VoiceAgentSpec,
    build_canary_pod_spec,
    compute_canary_revision,
    compute_revision,
)
from voiceplane_common.state import DEMAND_CHANNEL

from voiceplane_operator.host_network import (
    API_CALL_ERRORS,
    HostNetworkPolicySync,
    parse_skeletons,
)
from voiceplane_operator.leader import LeaseLeaderElector
from voiceplane_operator.pod_builder import PodSpecRejected, build_agent_pod_manifest
from voiceplane_operator.reconciler import PodSnapshot, plan_reconciliation
from voiceplane_operator.redis_sync import OperatorRedisSync

logger = logging.getLogger("voiceplane_operator")

_API_CALL_ERRORS = API_CALL_ERRORS
_REDIS_HEALTH_CHECK_SECONDS = 30
_DEMAND_PING_SECONDS = 15.0

POOL_GAUGE = Gauge(
    "voiceplane_operator_pool_pods",
    "Number of Voiceplane agent pods by agent and state",
    ["namespace", "agent", "state"],
)

_LEGACY_KOPF_FINALIZER = "kopf.zalando.org/KopfFinalizerMarker"

_core_v1: client.CoreV1Api | None = None
_custom_api: client.CustomObjectsApi | None = None
_redis: Redis | None = None
_redis_sync: OperatorRedisSync | None = None
_demand_task: asyncio.Task[Any] | None = None
_periodic_reconcile_task: asyncio.Task[Any] | None = None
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
    # RES-1: every Kubernetes call carries this timeout; every Redis command its own.
    k8s_request_timeout_seconds: float = Field(
        15.0, gt=0, validation_alias="VOICEPLANE_K8S_REQUEST_TIMEOUT_SECONDS"
    )
    redis_socket_timeout_seconds: float = Field(
        5.0, gt=0, validation_alias="VOICEPLANE_REDIS_SOCKET_TIMEOUT_SECONDS"
    )
    # Upper bound for one reconcile pass; a pass that hangs is abandoned and retried.
    reconcile_timeout_seconds: float = Field(
        120.0, gt=0, validation_alias="VOICEPLANE_RECONCILE_TIMEOUT_SECONDS"
    )
    # Periodic safety-net pass per agent. Pod events, spec changes and cold-start demand
    # drive the normal reconciles (OPR-2).
    reconcile_interval_seconds: float = Field(
        60.0, ge=5, validation_alias="VOICEPLANE_RECONCILE_INTERVAL_SECONDS"
    )
    reconcile_workers: int = Field(16, ge=1, validation_alias="VOICEPLANE_RECONCILE_WORKERS")
    max_pod_creates_per_pass: int = Field(
        50, ge=1, validation_alias="VOICEPLANE_MAX_POD_CREATES_PER_PASS"
    )
    pod_create_concurrency: int = Field(
        10, ge=1, validation_alias="VOICEPLANE_POD_CREATE_CONCURRENCY"
    )
    # OPR-5: per-revision backoff after pods crash before ever becoming ready.
    crash_backoff_base_seconds: float = Field(
        10.0, ge=0, validation_alias="VOICEPLANE_CRASH_BACKOFF_BASE_SECONDS"
    )
    crash_backoff_max_seconds: float = Field(
        300.0, ge=0, validation_alias="VOICEPLANE_CRASH_BACKOFF_MAX_SECONDS"
    )
    watch_list_chunk_size: int = Field(500, ge=1, validation_alias="VOICEPLANE_WATCH_CHUNK_SIZE")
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

    # RES-1: a stalled Valkey failover or half-open connection must fail a call, not hang the
    # per-agent lock forever. (Pub/sub reads block without socket_timeout by design; the demand
    # listener has its own liveness check.)
    _redis = Redis.from_url(
        operator_config.redis_url,
        decode_responses=True,
        username=operator_config.redis_username or None,
        password=operator_config.redis_password or None,
        socket_timeout=operator_config.redis_socket_timeout_seconds,
        socket_connect_timeout=operator_config.redis_socket_timeout_seconds,
        health_check_interval=_REDIS_HEALTH_CHECK_SECONDS,
    )
    _redis_sync = OperatorRedisSync(_redis)


def _k8s_timeout() -> float:
    return operator_config.k8s_request_timeout_seconds


def _format_api_error(exc: ApiException) -> str:
    if exc.body:
        try:
            parsed = json.loads(exc.body)
            if isinstance(parsed, dict) and parsed.get("message"):
                return str(parsed["message"])
        except ValueError:
            return str(exc.body).strip()
    return f"{exc.status} {exc.reason}".strip() if exc.status else str(exc)


def _describe_error(exc: BaseException) -> str:
    if isinstance(exc, ApiException):
        return _format_api_error(exc)
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__


class _NotLeader(Exception):  # noqa: N818 - control-flow signal, not an error
    """Leadership was lost during a pass: stop mutating (RES-6)."""


def _ensure_leader() -> None:
    if not _is_active_leader():
        raise _NotLeader


# ------------------------------------------------------------------ pod state transitions


def _json_pointer(key: str) -> str:
    return key.replace("~", "~0").replace("/", "~1")


_STATE_LABEL_PATH = f"/metadata/labels/{_json_pointer(LABEL_STATE)}"


async def transition_pod_state(
    namespace: str,
    pod_name: str,
    expected: PodState,
    new: PodState,
    *,
    annotations: dict[str, str] | None = None,
) -> bool:
    """Move a pod's state label from ``expected`` to ``new``, only if it is still ``expected``.

    A JSON patch whose first op ``test``s the current label makes the write conditional
    (POD-2): if the gateway moved the pod meanwhile (e.g. WARM -> ACTIVE on a claim, or back
    to WARM on a Cooldown release), the API server rejects the whole patch. False means the
    pod is gone or someone else moved it; the caller leaves that pod alone this pass.
    """
    assert _core_v1 is not None
    ops: list[dict[str, Any]] = [
        {"op": "test", "path": _STATE_LABEL_PATH, "value": expected.value},
        {"op": "replace", "path": _STATE_LABEL_PATH, "value": new.value},
    ]
    for key, value in (annotations or {}).items():
        path = f"/metadata/annotations/{_json_pointer(key)}"
        ops.append({"op": "add", "path": path, "value": value})
    try:
        await _core_v1.patch_namespaced_pod(
            name=pod_name,
            namespace=namespace,
            body=ops,
            _content_type="application/json-patch+json",
            _request_timeout=_k8s_timeout(),
        )
    except ApiException as exc:
        if exc.status in (404, 409, 422):
            logger.info(
                "Pod %s/%s is no longer %s (HTTP %s); not moving it to %s",
                namespace,
                pod_name,
                expected.value,
                exc.status,
                new.value,
            )
            return False
        raise
    return True


async def _mark_pod_draining(namespace: str, pod_name: str, now: float) -> bool:
    """ACTIVE -> DRAINING, conditional on the pod still being ACTIVE (POD-2, POD-13)."""
    return await transition_pod_state(
        namespace,
        pod_name,
        PodState.ACTIVE,
        PodState.DRAINING,
        annotations={
            ANNOTATION_DRAIN_STARTED_AT: str(now),
            "cluster-autoscaler.kubernetes.io/safe-to-evict": "false",
        },
    )


async def _delete_pod(
    namespace: str,
    pod_name: str,
    resource_version: str | None,
    *,
    grace_period_seconds: int | None = None,
) -> bool:
    """Delete a pod; with ``resource_version`` only if it has not changed since the LIST."""
    assert _core_v1 is not None
    opts: dict[str, Any] = {}
    if resource_version:
        opts["preconditions"] = client.V1Preconditions(resource_version=resource_version)
    if grace_period_seconds is not None:
        opts["grace_period_seconds"] = grace_period_seconds
    body = client.V1DeleteOptions(**opts) if opts else None
    try:
        await _core_v1.delete_namespaced_pod(
            name=pod_name, namespace=namespace, body=body, _request_timeout=_k8s_timeout()
        )
    except ApiException as exc:
        if exc.status == 404:
            return True
        if exc.status == 409:
            logger.info(
                "Pod %s/%s changed since it was listed; not deleting it", namespace, pod_name
            )
            return False
        raise
    return True


async def _per_pod[T](what: str, namespace: str, pod_name: str, step: Awaitable[T]) -> T | None:
    """ERR-4: one pod's API error (403, 409, 422, 5xx, timeout) skips that pod, not the pass.

    Redis errors are not caught: without Redis the claim checks cannot be trusted, so the
    pass stops and is retried.
    """
    try:
        return await step
    except _API_CALL_ERRORS as exc:
        logger.warning(
            "Could not %s pod %s/%s: %s", what, namespace, pod_name, _describe_error(exc)
        )
        return None


# ------------------------------------------------------------------- crash-loop backoff


@dataclass
class _CrashBackoff:
    failures: int
    until_monotonic: float
    reason: str


# (namespace, agent) -> revision -> backoff. In memory only: an operator restart (or a
# leadership change) starts the backoff over.
_crash_backoff: dict[tuple[str, str], dict[str, _CrashBackoff]] = {}


def _update_crash_backoff(
    key: tuple[str, str],
    snapshots: list[PodSnapshot],
    promoted_revisions: set[str],
    valid_revs: set[str],
) -> None:
    """OPR-5: a pod whose bot container exited before the pod ever became ready means the
    bot crashes on start. With ``restartPolicy: Never`` there is no CrashLoopBackOff, so the
    operator backs off pod creation per revision itself (exponential, capped).

    Only PENDING pods whose own container terminated count: a warm pod lost to an eviction,
    node shutdown or spot reclaim (pod-level ``status.reason``) is replaced at once.
    """
    per_rev = _crash_backoff.setdefault(key, {})
    for rev in list(per_rev):
        if rev not in valid_revs or rev in promoted_revisions:
            per_rev.pop(rev, None)  # a new revision, or a pod came up: start over
    crashed: dict[str, PodSnapshot] = {}
    for snap in snapshots:
        if (
            snap.phase == "Failed"
            and not snap.deleting
            and snap.state == PodState.PENDING
            and snap.exit_reason is not None
            and snap.pod_reason is None
            and snap.revision in valid_revs
            and snap.revision not in promoted_revisions
        ):
            crashed.setdefault(snap.revision, snap)
    now_mono = time.monotonic()
    for rev, snap in crashed.items():
        prev = per_rev.get(rev)
        failures = (prev.failures if prev else 0) + 1
        delay = min(
            operator_config.crash_backoff_max_seconds,
            operator_config.crash_backoff_base_seconds * (2 ** min(failures - 1, 30)),
        )
        per_rev[rev] = _CrashBackoff(
            failures=failures,
            until_monotonic=now_mono + delay,
            reason=f"Pod {snap.name} failed: {snap.exit_reason}",
        )
    if not per_rev:
        _crash_backoff.pop(key, None)


def _crash_backoff_remaining(key: tuple[str, str], revision: str) -> tuple[float, str] | None:
    entry = (_crash_backoff.get(key) or {}).get(revision)
    if entry is None:
        return None
    remaining = entry.until_monotonic - time.monotonic()
    return (remaining, entry.reason) if remaining > 0 else None


# ------------------------------------------------------------------------ reconcile pass


async def reconcile_agent(
    name: str,
    namespace: str,
    spec_dict: dict[str, Any],
    uid: str | None = None,
) -> dict[str, Any] | None:
    """Execute one full reconciliation cycle for a VoiceAgent."""
    if not _is_active_leader():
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
    key = (namespace, name)

    try:
        spec = VoiceAgentSpec.model_validate(spec_dict)
    except ValidationError as exc:
        # ERR-8: an invalid spec is a permanent condition; report it instead of retrying.
        first = exc.errors()[0] if exc.errors() else {}
        where = ".".join(str(p) for p in first.get("loc", ()))
        detail = f"{where}: {first.get('msg', 'invalid')}" if where else str(first.get("msg"))
        logger.error("VoiceAgent %s/%s has an invalid spec: %s", namespace, name, detail)
        return {"phase": "Rejected", "message": f"Invalid VoiceAgent spec ({detail})"}

    # The LIST stays a fresh read from the API server (not the watch cache): a lagging cache
    # would not yet show the pods this operator just created and could overshoot maxAgents.
    # Reconciles are coalesced per agent instead (OPR-2).
    pod_list = await _core_v1.list_namespaced_pod(
        namespace=namespace,
        label_selector=f"{LABEL_AGENT}={name},{LABEL_MANAGED_BY}={MANAGED_BY_VALUE}",
        _request_timeout=_k8s_timeout(),
    )
    # L4: labels are not ownership. Only pods whose ownerReference points at THIS
    # VoiceAgent (by uid) are managed; a look-alike labelled pod is ignored entirely.
    owned = [p for p in pod_list.items if _is_owned_by(p, uid)]
    snapshots = [PodSnapshot.from_k8s_pod(p.to_dict()) for p in owned]
    snapshot_by_name = {s.name: s for s in snapshots}
    resource_versions = {
        p.metadata.name: getattr(p.metadata, "resource_version", None) for p in owned
    }

    current_rev = compute_revision(spec)
    canary_rev = compute_canary_revision(spec)
    demand, stable_demand, canary_demand = await _redis_sync.get_demands(
        namespace, name, current_rev, canary_rev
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

    _ensure_leader()
    if _is_agent_deleted(key, uid):
        return None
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
        _ensure_leader()
        drained = await _per_pod(
            "mark DRAINING", namespace, pod_name, _mark_pod_draining(namespace, pod_name, now)
        )
        if drained:
            logger.info("Marked old-revision active pod %s/%s as DRAINING", namespace, pod_name)

    # Promote newly ready pending pods to WARM, then publish the cold-start wakeup. The label
    # is patched first (POD-2): once a pod is in the Redis warm set a gateway may claim it and
    # patch ACTIVE, and a later operator WARM write would overwrite that on a live call.
    promoted_revisions: set[str] = set()
    promoted_pods_by_rev: dict[str, set[str]] = {}
    for pod in plan.pods_to_mark_warm:
        if not pod.pod_ip:
            continue
        _ensure_leader()
        moved = await _per_pod(
            "promote to WARM",
            namespace,
            pod.name,
            transition_pod_state(namespace, pod.name, PodState.PENDING, PodState.WARM),
        )
        if not moved:
            continue
        promoted_revisions.add(pod.revision)
        promoted_pods_by_rev.setdefault(pod.revision, set()).add(pod.name)
        await _redis_sync.register_warm_pod(
            namespace=namespace,
            agent=name,
            revision=pod.revision,
            pod_name=pod.name,
            pod_ip=pod.pod_ip,
            runner_port=pod.runner_port,
            publish_ready=True,
        )
        logger.info("Promoted pod %s/%s to WARM (ip=%s)", namespace, pod.name, pod.pod_ip)

    # Keep existing warm pods synchronized in Redis and prune ghost members no longer backed
    # by a live warm pod (OPR-2, M-18). Always inspect valid revisions even when no warm pods
    # remain locally so out-of-band deleted pods do not linger in warm_pool_key.
    _ensure_leader()
    revs_to_sync = set(valid_revs) | {p.revision for p in plan.pods_to_sync_warm_redis}
    members = await _redis_sync.warm_pool_members(namespace, name, revs_to_sync)
    live_warm_by_rev: dict[str, set[str]] = {rev: set() for rev in revs_to_sync}
    for rev, pod_names in promoted_pods_by_rev.items():
        live_warm_by_rev.setdefault(rev, set()).update(pod_names)
    for pod in plan.pods_to_sync_warm_redis:
        if pod.pod_ip:
            live_warm_by_rev.setdefault(pod.revision, set()).add(pod.name)
            if pod.name not in members.get(pod.revision, set()):
                await _redis_sync.register_warm_pod(
                    namespace=namespace,
                    agent=name,
                    revision=pod.revision,
                    pod_name=pod.name,
                    pod_ip=pod.pod_ip,
                    runner_port=pod.runner_port,
                    publish_ready=False,
                )
    # On Cooldown agents, an ACTIVE pod from our LIST may have just completed and returned
    # to warm_pool_key via the Gateway after the LIST; do not evict it as a ghost.
    cooldown_returning: set[tuple[str, str]] = set()
    if spec.scaling.reusePolicy == ReusePolicy.COOLDOWN:
        cooldown_returning = {
            (s.revision, s.name)
            for s in snapshots
            if not s.deleting
            and s.phase not in ("Succeeded", "Failed")
            and s.state == PodState.ACTIVE
            and s.revision in valid_revs
        }
    for rev, redis_pods in members.items():
        live_for_rev = live_warm_by_rev.get(rev, set())
        for ghost_pod in sorted(redis_pods - live_for_rev):
            if (rev, ghost_pod) in cooldown_returning:
                continue
            await _redis_sync.remove_warm_pod(namespace, name, rev, ghost_pod)

    # M-13: keep deleting ACTIVE/DRAINING pods (and expired pods being deleted this pass) in
    # live_active_or_draining until they actually exit (Succeeded/Failed/gone) so the gateway
    # never admits sessions beyond maxAgents while a terminating pod still holds a live call.
    live_active_or_draining: set[str] = {
        s.name
        for s in snapshots
        if s.phase not in ("Succeeded", "Failed")
        and s.state in (PodState.ACTIVE, PodState.DRAINING)
    }
    deleted_pods: set[str] = set()

    # Delete terminated / failed / old-warm / excess pods (checking Redis claims first!)
    for pod_name in plan.pods_to_delete:
        _ensure_leader()
        unconditional = pod_name in plan.pods_to_delete_unconditional
        if not unconditional and await _redis_sync.is_pod_claimed(namespace, name, pod_name):
            live_active_or_draining.add(pod_name)
            snap = snapshot_by_name.get(pod_name)
            if snap is not None and snap.revision not in valid_revs:
                # Claimed after the LIST. Drain it only once the gateway has moved it to ACTIVE:
                # while it is still WARM a DRAINING label would make the gateway's WARM -> ACTIVE
                # transition fail. If it is not ACTIVE yet, the next pass drains it.
                if await _per_pod(
                    "mark DRAINING",
                    namespace,
                    pod_name,
                    _mark_pod_draining(namespace, pod_name, now),
                ):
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

        # Scale-down / recycle deletes carry a resourceVersion precondition: a pod the
        # gateway touched since the LIST (claim label patch) is left for the next pass.
        rv = None if unconditional else resource_versions.get(pod_name)
        grace_override = plan.pods_to_delete_grace_seconds.get(pod_name)
        if await _per_pod(
            "delete",
            namespace,
            pod_name,
            _delete_pod(namespace, pod_name, rv, grace_period_seconds=grace_override),
        ):
            deleted_pods.add(pod_name)
            logger.info("Deleted pod %s/%s", namespace, pod_name)

    _ensure_leader()
    # POD-12: only rebuild Redis' active set from the LIST when Redis lost its data; on a
    # healthy Redis a stale LIST could re-add a just-released pod with an old owner key.
    rehydrate = await _redis_sync.needs_active_rehydrate(namespace, name)
    evicted_active = await _redis_sync.reconcile_active_set(
        namespace=namespace,
        agent=name,
        live_active_or_draining_pods=live_active_or_draining,
        now=now,
        live_pod_snapshots=snapshots if rehydrate else None,
        session_ttl_seconds=spec.session.maxDurationSeconds + 120,
    )
    if rehydrate:
        await _redis_sync.mark_active_hydrated(namespace, name)
    if evicted_active:
        logger.info(
            "Evicted stale active_set entries for %s/%s: %s", namespace, name, evicted_active
        )

    _update_crash_backoff(key, snapshots, promoted_revisions, valid_revs)
    backoff_message: str | None = None
    held_back = 0
    for attr, rev in (
        ("pods_to_create", plan.current_revision),
        ("canary_pods_to_create", plan.canary_revision),
    ):
        wanted = getattr(plan, attr)
        if not wanted or not rev:
            continue
        backoff = _crash_backoff_remaining(key, rev)
        if backoff is None:
            continue
        remaining, reason = backoff
        setattr(plan, attr, 0)
        held_back += wanted
        backoff_message = f"{reason}; pod creation backs off for {math.ceil(remaining)}s"
        _schedule_reconcile(namespace, name, remaining + 0.5)
    if held_back:
        plan.counts.pending = max(0, plan.counts.pending - held_back)
        plan.counts.total = max(0, plan.counts.total - held_back)

    # Spawn new pre-warmed pods to satisfy minAgents + demand (stable + canary tracks)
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
            "conditions": [],
        }
    if (plan.pods_to_create or plan.canary_pods_to_create) and _host_network is not None:
        # A new tenant namespace gets its node-address policy before its first agent pod, not
        # one resync later (the agent could not reach a host-network LiveKit/SIP until then).
        # Per-namespace and time-bounded: it never waits behind a full resync (HN-1).
        try:
            await _host_network.ensure_tenant_namespace(
                namespace, timeout=operator_config.k8s_request_timeout_seconds
            )
        except Exception as exc:
            logger.warning(
                "Could not apply host-network NetworkPolicy in %s: %s",
                namespace,
                _describe_error(exc),
            )

    create_batches: list[tuple[int, str, VoiceAgentSpec]] = [
        (plan.pods_to_create, plan.current_revision, spec)
    ]
    if plan.canary_pods_to_create and plan.canary_revision:
        create_batches.append(
            (plan.canary_pods_to_create, plan.canary_revision, build_canary_pod_spec(spec))
        )

    # Build (and validate) every manifest first, then create them concurrently (OPR-4).
    manifests: list[tuple[str, dict[str, Any]]] = []
    if uid:
        for count, rev, pod_spec in create_batches:
            for _ in range(count):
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
                        "conditions": [],
                    }
                manifests.append((rev, manifest))

    total_planned_creates = len(manifests)
    cap = max(1, operator_config.max_pod_creates_per_pass)
    if len(manifests) > cap:
        # The rest is created by an immediate follow-up pass (the agent is marked dirty), so
        # one burst never holds the agent for the whole scale-up.
        manifests = manifests[:cap]
        _request_reconcile(namespace, name)

    create_errors: list[str] = []
    sem = asyncio.Semaphore(max(1, operator_config.pod_create_concurrency))

    async def _create(rev: str, manifest: dict[str, Any]) -> bool:
        async with sem:
            if create_errors or not _is_active_leader() or _is_agent_deleted(key, uid):
                return False  # stop after the first failure, loss of leadership, or agent delete
            try:
                await _core_v1.create_namespaced_pod(
                    namespace=namespace, body=manifest, _request_timeout=_k8s_timeout()
                )
            except _API_CALL_ERRORS as exc:
                err_detail = _describe_error(exc)
                create_errors.append(f"Failed to create pod: {err_detail}")
                logger.warning(
                    "Failed to create pod for %s/%s (rev=%s): %s", namespace, name, rev, err_detail
                )
                return False
            logger.info(
                "Created pre-warm pod %s/%s (rev=%s)", namespace, manifest["metadata"]["name"], rev
            )
            return True

    results = await asyncio.gather(*(_create(rev, m) for rev, m in manifests))
    created_count = sum(1 for r in results if r)
    create_error = create_errors[0] if create_errors else None

    if create_error is not None or created_count < total_planned_creates:
        uncreated = max(0, total_planned_creates - created_count)
        plan.counts.pending = max(0, plan.counts.pending - uncreated)
        plan.counts.total = max(0, plan.counts.total - uncreated)

    if _is_agent_deleted(key, uid):
        return None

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

    status_message = create_error or backoff_message or waiting_error
    status_phase = "Degraded" if status_message else plan.phase

    conditions: list[dict[str, Any]] = []
    if backoff_message:
        conditions.append(
            {
                "type": "Degraded",
                "status": "True",
                "reason": "PodCrashLoop",
                "message": backoff_message,
            }
        )

    status_out: dict[str, Any] = {
        "currentRevision": plan.current_revision,
        "canaryRevision": plan.canary_revision,
        "phase": status_phase,
        "counts": plan.counts.model_dump(),
        "message": status_message,
        "conditions": conditions,
    }
    return status_out


def _is_owned_by(pod: Any, uid: str | None) -> bool:
    if not uid:
        return False
    refs = getattr(pod.metadata, "owner_references", None) or []
    return any(
        getattr(ref, "uid", None) == uid and getattr(ref, "kind", None) == CRD_KIND for ref in refs
    )


async def _namespace_isolated(namespace: str) -> bool:
    if not operator_config.require_network_policy:
        return True
    if _networking_v1 is None:
        return False
    try:
        policy = await _networking_v1.read_namespaced_network_policy(
            name=AGENT_NETWORK_POLICY_NAME, namespace=namespace, _request_timeout=_k8s_timeout()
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
    except (TimeoutError, aiohttp.ClientError) as exc:
        logger.warning("Could not verify NetworkPolicy in %s: %s", namespace, _describe_error(exc))
        return False


# ------------------------------------------------------------- coalescing work scheduler
#
# OPR-2/OPR-3/OPR-6: every trigger (VoiceAgent watch event, pod event, cold-start demand
# message, timer, leadership gain) only marks the agent dirty and queues it once. A bounded
# pool of workers drains the queue. A worker that finds the agent already being reconciled
# leaves it to that run, which loops while the agent is dirty, so any number of events that
# arrive during a pass collapse into exactly one follow-up pass.


@dataclass
class _AgentRef:
    spec: dict[str, Any]
    uid: str | None
    generation: int | None
    deleting: bool = False


# Latest VoiceAgent spec per agent, fed by the VoiceAgent watch (no GET per pod event).
_agents: dict[tuple[str, str], _AgentRef] = {}
# Agents whose DELETED event was seen; their late pod events are ignored without a GET.
_deleted_agents: set[tuple[str, str]] = set()
_dirty: set[tuple[str, str]] = set()
_queued: set[tuple[str, str]] = set()
_queue: asyncio.Queue[tuple[str, str]] | None = None
_workers: list[asyncio.Task[Any]] = []
_retry_delays: dict[tuple[str, str], float] = {}
_RETRY_BASE_SECONDS = 2.0
_RETRY_MAX_SECONDS = 60.0


def _request_reconcile(namespace: str, name: str) -> None:
    """Mark an agent dirty and queue it once (non-blocking; safe from any trigger)."""
    key = (namespace, name)
    _dirty.add(key)
    if _queue is None or key in _queued:
        return
    _queued.add(key)
    _queue.put_nowait(key)


def _schedule_reconcile(namespace: str, name: str, delay: float) -> None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    loop.call_later(max(0.0, delay), _request_reconcile, namespace, name)


def _request_all_reconciles() -> None:
    for namespace, name in list(_agents):
        _request_reconcile(namespace, name)


def _remember_agent(raw: dict[str, Any]) -> tuple[tuple[str, str], _AgentRef, _AgentRef | None]:
    meta = raw.get("metadata") or {}
    key = (meta.get("namespace") or "", meta.get("name") or "")
    ref = _AgentRef(
        spec=copy.deepcopy(dict(raw.get("spec") or {})),
        uid=meta.get("uid"),
        generation=meta.get("generation"),
        deleting=bool(meta.get("deletionTimestamp")),
    )
    prev = _agents.get(key)
    _agents[key] = ref
    _deleted_agents.discard(key)
    return key, ref, prev


async def _agent_ref(namespace: str, name: str) -> _AgentRef | None:
    key = (namespace, name)
    ref = _agents.get(key)
    if ref is not None:
        return ref
    if key in _deleted_agents or _custom_api is None:
        return None
    try:
        crd = await _custom_api.get_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural=CRD_PLURAL,
            name=name,
            _request_timeout=_k8s_timeout(),
        )
    except ApiException as exc:
        if exc.status == 404:
            return None
        raise
    return _remember_agent(crd)[1]


async def _run_reconcile(namespace: str, name: str) -> None:
    """Reconcile a dirty agent until it is no longer dirty.

    Returns at once if the agent is not dirty (a running pass already consumed the mark) or
    if another run holds its lock: that run checks the dirty mark again before it releases
    the lock, with no await in between, so no mark is lost.
    """
    key = (namespace, name)
    lock = _agent_lock(namespace, name)
    if key not in _dirty or lock.locked():
        return
    async with lock:
        while key in _dirty:
            _dirty.discard(key)
            if not _is_active_leader():
                return
            ref = await _agent_ref(namespace, name)
            if ref is None or ref.deleting:
                return
            try:
                async with asyncio.timeout(operator_config.reconcile_timeout_seconds):
                    await _reconcile_and_patch_locked(name, namespace, ref.spec, ref.uid)
            except _NotLeader:
                logger.info("Lost leadership while reconciling %s/%s; stopped", namespace, name)
                return


async def _reconcile_worker() -> None:
    assert _queue is not None
    while True:
        key = await _queue.get()
        _queued.discard(key)
        try:
            await _run_reconcile(*key)
            _retry_delays.pop(key, None)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            delay = min(_RETRY_MAX_SECONDS, _retry_delays.get(key, _RETRY_BASE_SECONDS / 2) * 2)
            _retry_delays[key] = delay
            logger.warning(
                "Reconcile of %s/%s failed (%s); retrying in %.0fs",
                key[0],
                key[1],
                _describe_error(exc),
                delay,
                exc_info=not isinstance(exc, ApiException | TimeoutError),
            )
            _schedule_reconcile(key[0], key[1], delay)
        finally:
            _queue.task_done()


def _start_workers() -> None:
    global _queue
    if _queue is None:
        _queue = asyncio.Queue()
    for i in range(max(1, operator_config.reconcile_workers)):
        _workers.append(asyncio.create_task(_reconcile_worker(), name=f"reconcile-worker-{i}"))
    # Anything marked dirty before the pool existed.
    for namespace, name in list(_dirty):
        _request_reconcile(namespace, name)


def _is_agent_deleted(key: tuple[str, str], uid: str | None) -> bool:
    """True when ``(namespace, name)`` was deleted or replaced by a newer UID (M-16)."""
    if key in _deleted_agents:
        return True
    ref = _agents.get(key)
    return bool(ref is not None and uid and ref.uid and ref.uid != uid)


def _on_leadership_change(is_leader: bool) -> None:
    # ERR-8: a cached status from an earlier term may be wrong (the other leader wrote since).
    _last_patched_status.clear()
    # M-14: clear cached host-network policy hashes/CIDRs so a newly elected leader re-verifies.
    if _host_network is not None:
        _host_network.reset_cache()
    if is_leader:
        logger.info("Leadership gained; reconciling all %d known agents", len(_agents))
        _request_all_reconciles()
    else:
        _dirty.clear()


async def _demand_listener_loop() -> None:
    """Listen to Redis cold-start demand notifications with reconnect backoff on disconnects.

    OPR-3: a message only marks its agent dirty; the worker pool reconciles. The loop never
    awaits a reconcile, so one slow agent cannot delay wake-ups for others and the
    subscriber does not fall behind.
    """
    assert _redis is not None
    backoff = 0.5
    loop = asyncio.get_running_loop()
    while True:
        pubsub = _redis.pubsub()
        try:
            await pubsub.subscribe(DEMAND_CHANNEL)
            logger.info("Subscribed to Redis cold-start demand channel")
            backoff = 0.5
            # Wake-ups published while unsubscribed are lost: catch up on every agent.
            if _is_active_leader():
                _request_all_reconciles()
            last_seen = last_ping = loop.time()
            while True:
                message = await pubsub.get_message(timeout=1.0)
                now = loop.time()
                if message is not None:
                    last_seen = now
                    if message.get("type") == "message" and _is_active_leader():
                        try:
                            payload = json.loads(message["data"])
                            _request_reconcile(payload["namespace"], payload["agent"])
                        except (ValueError, KeyError, TypeError):
                            logger.warning("Ignoring malformed cold-start demand message")
                    continue
                # Liveness: a half-open connection delivers nothing, so ping and expect a pong.
                if now - last_ping >= _DEMAND_PING_SECONDS:
                    await pubsub.ping()
                    last_ping = now
                if now - last_seen > 3 * _DEMAND_PING_SECONDS:
                    raise ConnectionError("cold-start demand subscription went silent")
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


async def _reconcile_and_patch_locked(
    name: str, namespace: str, spec: dict[str, Any], uid: str | None
) -> None:
    status = await reconcile_agent(name=name, namespace=namespace, spec_dict=spec, uid=uid)
    if status is None:
        return
    key = (namespace, name)
    if _last_patched_status.get(key) != status:
        _ensure_leader()
        if await _patch_crd_status(namespace, name, status):
            _last_patched_status[key] = status
        else:
            # ERR-8: never keep a cached status the API server did not accept.
            _last_patched_status.pop(key, None)


async def _reconcile_and_patch(
    name: str, namespace: str, spec: dict[str, Any], uid: str | None
) -> None:
    """Reconcile one agent now with the given spec (serialized with every other run)."""
    if not _is_active_leader():
        return
    async with _agent_lock(namespace, name):
        try:
            async with asyncio.timeout(operator_config.reconcile_timeout_seconds):
                await _reconcile_and_patch_locked(name, namespace, spec, uid)
        except _NotLeader:
            logger.info("Lost leadership while reconciling %s/%s; stopped", namespace, name)


async def _patch_crd_status(namespace: str, name: str, status: dict[str, Any]) -> bool:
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
            _request_timeout=_k8s_timeout(),
        )
    except ApiException as exc:
        if exc.status != 404:
            logger.warning("Failed to patch CRD status for %s/%s: %s", namespace, name, exc)
        return False
    except (TimeoutError, aiohttp.ClientError) as exc:
        logger.warning(
            "Failed to patch CRD status for %s/%s: %s", namespace, name, _describe_error(exc)
        )
        return False
    return True


@kopf.on.startup()
async def on_startup(settings: kopf.OperatorSettings, **_kwargs: Any) -> None:
    global _demand_task, _periodic_reconcile_task, _leader_elector
    global _host_network, _host_network_task
    settings.posting.level = logging.WARNING
    settings.watching.connect_timeout = 30
    settings.watching.server_timeout = 60
    # OPR-1: filter pods server-side. Handler ``labels=`` filters run client-side, so without
    # this every replica would watch (and hold in memory) every pod in the cluster.
    settings.watching.label_selectors["v1", "pods"] = f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE}"
    # The initial LIST of every watched resource is fetched in pages, not in one response.
    settings.watching.chunk_size = operator_config.watch_list_chunk_size
    # RES-6: HA is the Lease election above, not kopf peering. Without this, kopf auto-joins
    # the cluster's "default" KopfPeering when that CRD exists, and another kopf operator with
    # a higher priority would pause this one. (Same as ``kopf run --standalone``.)
    settings.peering.standalone = True

    if not operator_config.internal_auth_secret:
        # M3/C1: without the master secret pods would get no command keys and every runner
        # would refuse activation; fail loudly instead of running half-configured.
        raise kopf.PermanentError("VOICEPLANE_INTERNAL_AUTH_SECRET is required")
    if operator_config.expected_policy_spec is _INVALID_POLICY_JSON:
        raise kopf.PermanentError("VOICEPLANE_AGENT_NETWORK_POLICY_SPEC_JSON is invalid JSON")

    start_http_server(operator_config.metrics_port)
    logger.info("Operator Prometheus metrics listening on :%d", operator_config.metrics_port)

    await _init_clients()
    _start_workers()
    if operator_config.leader_election:
        _leader_elector = LeaseLeaderElector(
            namespace=operator_config.operator_namespace,
            lease_name=operator_config.leader_lease_name,
            on_change=_on_leadership_change,
        )
        await _leader_elector.start()
    _demand_task = asyncio.create_task(_demand_listener_loop(), name="redis-demand-listener")
    _periodic_reconcile_task = asyncio.create_task(
        _periodic_reconcile_loop(), name="periodic-reconcile"
    )
    if operator_config.host_network_policies is not None:
        _host_network = HostNetworkPolicySync(
            skeletons=operator_config.host_network_policies,
            release_namespace=operator_config.operator_namespace,
            operator_deployment=operator_config.operator_deployment,
            is_leader=_is_active_leader,
            resync_seconds=operator_config.host_network_resync_seconds,
            request_timeout=operator_config.k8s_request_timeout_seconds,
        )
        _host_network_task = asyncio.create_task(_host_network.run(), name="host-network-policies")


@kopf.on.cleanup()
async def on_cleanup(**_kwargs: Any) -> None:
    global _queue, _demand_task, _periodic_reconcile_task, _host_network_task
    for task in (_demand_task, _periodic_reconcile_task, _host_network_task, *_workers):
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
    _demand_task = None
    _periodic_reconcile_task = None
    _host_network_task = None
    _workers.clear()
    _queue = None
    _queued.clear()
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


def _forget_agent(namespace: str, name: str) -> None:
    key = (namespace, name)
    _agents.pop(key, None)
    _deleted_agents.add(key)
    _dirty.discard(key)
    _last_patched_status.pop(key, None)
    _crash_backoff.pop(key, None)
    _retry_delays.pop(key, None)
    lock = _reconcile_locks.get(key)
    if lock is not None and not lock.locked():
        # A running reconcile keeps its lock; popping it would let a second run start.
        _reconcile_locks.pop(key, None)
    for state_name in ("pending", "warm", "active", "draining"):
        with contextlib.suppress(KeyError):
            POOL_GAUGE.remove(namespace, name, state_name)


async def _strip_legacy_kopf_finalizer(namespace: str, name: str, finalizers: list[str]) -> None:
    """Remove Kopf's legacy timer finalizer so VoiceAgents never strand in Terminating (M-17)."""
    if _custom_api is None or not _is_active_leader():
        return
    remaining = [f for f in finalizers if f != _LEGACY_KOPF_FINALIZER]
    try:
        await _custom_api.patch_namespaced_custom_object(
            group=CRD_GROUP,
            version=CRD_VERSION,
            namespace=namespace,
            plural=CRD_PLURAL,
            name=name,
            body={"metadata": {"finalizers": remaining}},
            _content_type="application/merge-patch+json",
            _request_timeout=_k8s_timeout(),
        )
        logger.info("Removed legacy Kopf finalizer from VoiceAgent %s/%s", namespace, name)
    except ApiException as exc:
        if exc.status not in (404, 409):
            logger.warning(
                "Could not remove legacy Kopf finalizer from %s/%s: %s",
                namespace,
                name,
                _format_api_error(exc),
            )
    except (TimeoutError, aiohttp.ClientError) as exc:
        logger.warning(
            "Could not remove legacy Kopf finalizer from %s/%s: %s",
            namespace,
            name,
            _describe_error(exc),
        )


# VoiceAgents are observed through the raw watch (``on.event``) rather than kopf's
# create/update/resume handlers (RES-6, OPR-6): those persist "handled" state on the object,
# so a standby replica that no-ops would mark a change handled before the leader saw it.
# The watch feeds the spec cache on every replica; only the leader acts. The initial listing
# (kopf's resume) only queues agents, so the bounded worker pool staggers the start-up work.
@kopf.on.event(CRD_GROUP, CRD_VERSION, CRD_PLURAL)
async def on_agent_event(event: dict[str, Any], **_kwargs: Any) -> None:
    raw = event.get("object") or {}
    meta = raw.get("metadata") or {}
    namespace, name = meta.get("namespace") or "", meta.get("name") or ""
    if not namespace or not name:
        return
    if event.get("type") == "DELETED":
        cached = _agents.get((namespace, name))
        if cached is not None and cached.uid and meta.get("uid") and cached.uid != meta["uid"]:
            # A late DELETED of an earlier object with the same name: the agent was already
            # re-created, so keep its cache entry and its Redis state.
            return
        await on_agent_deleted(namespace, name, raw.get("status") or {}, uid=meta.get("uid"))
        return
    key, ref, prev = _remember_agent(raw)
    finalizers = meta.get("finalizers") or []
    if _LEGACY_KOPF_FINALIZER in finalizers and _is_active_leader():
        await _strip_legacy_kopf_finalizer(namespace, name, list(finalizers))
    if ref.deleting:
        return
    # New (or first seen at start-up), spec changed (generation), or re-created. Status
    # patches do not bump the generation, so our own writes do not trigger a pass.
    changed = prev is None or prev.generation != ref.generation or prev.uid != ref.uid
    if changed and _is_active_leader():
        _request_reconcile(*key)


async def on_agent_deleted(
    namespace: str,
    name: str,
    status: dict[str, Any],
    *,
    uid: str | None = None,
) -> None:
    """Serialize agent deletion with any in-flight reconcile pass so Redis keys, Prometheus
    gauges, and per-agent locks are never leaked or resurrected (M-16)."""
    key = (namespace, name)
    cached = _agents.get(key)
    if cached is not None and uid and cached.uid and cached.uid != uid:
        return
    # Extract revisions before popping _agents in case status was never patched yet.
    current_rev = status.get("currentRevision", "")
    canary_rev = status.get("canaryRevision")
    if (not current_rev or canary_rev is None) and cached is not None:
        with contextlib.suppress(ValidationError):
            parsed_spec = VoiceAgentSpec.model_validate(cached.spec)
            current_rev = current_rev or compute_revision(parsed_spec)
            if canary_rev is None:
                canary_rev = compute_canary_revision(parsed_spec)

    # Signal any in-flight reconcile_agent pass to stop before writing final state.
    _agents.pop(key, None)
    _deleted_agents.add(key)
    _dirty.discard(key)

    lock = _agent_lock(namespace, name)
    async with lock:
        # Re-check in case a brand-new CR with the same name was created while waiting on lock.
        recreated = _agents.get(key)
        if recreated is not None and uid and recreated.uid and recreated.uid != uid:
            return
        _forget_agent(namespace, name)
        if _is_active_leader() and _redis_sync is not None:
            await _redis_sync.cleanup_agent(
                namespace,
                name,
                current_rev,
                canary_rev,
            )

    # Lock is now released: drop it from _reconcile_locks so deleted agents never leak locks.
    if _reconcile_locks.get(key) is lock and not lock.locked() and key in _deleted_agents:
        _reconcile_locks.pop(key, None)


def _timer_initial_delay(**_kwargs: Any) -> float:
    # Spread the periodic passes of all agents over the interval instead of a burst.
    return secrets.SystemRandom().uniform(0.0, operator_config.reconcile_interval_seconds)


async def _periodic_reconcile_loop() -> None:
    """Leader-only periodic safety net (watchdogs, cooldown expiry, Redis self-heal).

    Replaces ``@kopf.timer`` (M-17): Kopf timers force ``requires_finalizer=True`` on every
    watched CR even on standby replicas under ``standalone=True``, causing finalizer patch
    races and stranding CRs in Terminating when the operator is scaled to 0.
    """
    interval = max(5.0, float(operator_config.reconcile_interval_seconds))
    await asyncio.sleep(_timer_initial_delay())
    while True:
        if _is_active_leader():
            for (namespace, name), ref in list(_agents.items()):
                if not ref.deleting:
                    _request_reconcile(namespace, name)
        await asyncio.sleep(interval)


@kopf.on.event("", "v1", "pods", labels={LABEL_MANAGED_BY: MANAGED_BY_VALUE})
async def on_pod_event(meta: dict[str, Any], namespace: str, **_kwargs: Any) -> None:
    """Queue a reconcile of the owning VoiceAgent whenever a managed pod changes state."""
    if not _is_active_leader():
        return
    agent_name = (meta.get("labels") or {}).get(LABEL_AGENT)
    if not agent_name:
        return
    _request_reconcile(namespace, agent_name)
