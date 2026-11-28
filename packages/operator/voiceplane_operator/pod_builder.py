"""Builds Kubernetes Pod manifests for VoiceAgent pool instances."""

from __future__ import annotations

import hashlib
import secrets
from typing import Any

from voiceplane_common.auth import runner_callback_key, runner_command_key
from voiceplane_common.constants import (
    ANNOTATION_POD_PORT,
    CRD_API_VERSION,
    CRD_KIND,
    LABEL_AGENT,
    LABEL_MANAGED_BY,
    LABEL_REVISION,
    LABEL_STATE,
    MANAGED_BY_VALUE,
    PodState,
    canary_code_configmap_name,
    code_configmap_name,
    legacy_canary_code_configmap_name,
)
from voiceplane_common.crd import VoiceAgentSpec
from voiceplane_common.profiles import resolve_resources

_RESERVED_ENV_VARS: frozenset[str] = frozenset(
    {
        "POD_NAME",
        "POD_NAMESPACE",
        "POD_IP",
        "RUNNER_PORT",
        "RUNNER_HOST",
    }
)
# Block every platform/runner/telemetry control prefix so tenants cannot enable --dev,
# alter drain/auto-exit behavior, or override OTLP settings via spec.env.
_RESERVED_ENV_PREFIXES: tuple[str, ...] = ("VOICEPLANE_", "RUNNER_", "OTEL_")


def _is_reserved_env(name: str) -> bool:
    upper = name.upper()
    return upper in _RESERVED_ENV_VARS or upper.startswith(_RESERVED_ENV_PREFIXES)


def _build_pod_name(agent_name: str, revision: str, suffix: str) -> str:
    """Build a valid Kubernetes pod name (<= 63 chars)."""
    tail = f"-{revision[:6]}-{suffix}"
    max_prefix = 63 - len(tail)
    if len(agent_name) <= max_prefix:
        return f"{agent_name}{tail}"
    digest = hashlib.sha256(agent_name.encode("utf-8")).hexdigest()[:6]
    trimmed = agent_name[: max(1, max_prefix - 7)].rstrip("-")
    return f"{trimmed}-{digest}{tail}"

_DEFAULT_CACHE_ENV: tuple[tuple[str, str], ...] = (
    ("HOME", "/tmp"),
    ("XDG_CACHE_HOME", "/tmp/.cache"),
    ("HF_HOME", "/tmp/.cache/huggingface"),
    ("NUMBA_CACHE_DIR", "/tmp/.cache/numba"),
)


class PodSpecRejected(ValueError):
    """The tenant-supplied agent spec asks for something the platform does not allow."""


def validate_tenant_pod_spec(
    agent_name: str,
    spec: VoiceAgentSpec,
    *,
    allowed_service_accounts: frozenset[str] = frozenset(),
    allowed_toleration_keys: frozenset[str] = frozenset(),
    allowed_node_selector_keys: frozenset[str] = frozenset(),
) -> None:
    """Operator-side validation of tenant-controlled pod fields (M2, L13).

    The CRD is tenant-writable through the gateway, so the operator re-checks everything that
    affects placement or what the pod can read, using allowlists set by the platform admin.
    """
    if spec.serviceAccountName and spec.serviceAccountName not in allowed_service_accounts:
        raise PodSpecRejected(
            f"ServiceAccount '{spec.serviceAccountName}' is not in the platform allowlist"
        )
    for key in spec.nodeSelector:
        if key not in allowed_node_selector_keys:
            raise PodSpecRejected(f"nodeSelector key '{key}' is not allowed")
    for tol in spec.tolerations:
        key = str(tol.get("key") or "")
        if not key or key not in allowed_toleration_keys:
            raise PodSpecRejected(f"toleration '{key or '<any>'}' is not allowed")
    # The legacy canary name is still accepted: canaries deployed before SPEC-3 reference it.
    allowed_cms = {
        code_configmap_name(agent_name),
        canary_code_configmap_name(agent_name),
        legacy_canary_code_configmap_name(agent_name),
    }
    if spec.codeConfigMap and spec.codeConfigMap not in allowed_cms:
        raise PodSpecRejected(
            f"codeConfigMap must be the managed '{code_configmap_name(agent_name)}' "
            f"or '{canary_code_configmap_name(agent_name)}'"
        )


def rewrite_image_registry(image: str, registry: str | None) -> str:
    """Rewrite a container image reference to point to an air-gapped internal registry."""
    reg = (registry or "").strip().rstrip("/")
    if not reg:
        return image
    parts = image.split("/")
    first = parts[0]
    if len(parts) > 1 and ("." in first or ":" in first or first == "localhost"):
        rest = "/".join(parts[1:])
        return f"{reg}/{rest}"
    return f"{reg}/{image}"


def build_agent_pod_manifest(
    agent_name: str,
    namespace: str,
    revision: str,
    spec: VoiceAgentSpec,
    owner_uid: str | None = None,
    default_otlp_endpoint: str | None = None,
    internal_auth_secret: str | None = None,
    default_image_registry: str | None = None,
    default_image_pull_secrets: list[str] | None = None,
    allowed_service_accounts: frozenset[str] = frozenset(),
    allowed_toleration_keys: frozenset[str] = frozenset(),
    allowed_node_selector_keys: frozenset[str] = frozenset(),
    force_image_pull_always: bool = True,
) -> dict[str, Any]:
    """Build a Pod manifest for a single pre-warmed Voiceplane agent instance."""
    validate_tenant_pod_spec(
        agent_name,
        spec,
        allowed_service_accounts=allowed_service_accounts,
        allowed_toleration_keys=allowed_toleration_keys,
        allowed_node_selector_keys=allowed_node_selector_keys,
    )
    suffix = secrets.token_hex(3)
    pod_name = _build_pod_name(agent_name, revision, suffix)
    resources = resolve_resources(spec.agentProfile, spec.resources)
    resolved_image = rewrite_image_registry(spec.image, default_image_registry)

    env_list: list[dict[str, Any]] = [
        {
            "name": "POD_NAME",
            "valueFrom": {"fieldRef": {"fieldPath": "metadata.name"}},
        },
        {
            "name": "POD_NAMESPACE",
            "valueFrom": {"fieldRef": {"fieldPath": "metadata.namespace"}},
        },
        {
            "name": "POD_IP",
            "valueFrom": {"fieldRef": {"fieldPath": "status.podIP"}},
        },
        {"name": "VOICEPLANE_AGENT_NAME", "value": agent_name},
        {"name": "VOICEPLANE_REVISION", "value": revision},
        {"name": "RUNNER_PORT", "value": str(spec.runnerPort)},
        {"name": "VOICEPLANE_REUSE_POLICY", "value": spec.scaling.reusePolicy.value},
        {
            "name": "VOICEPLANE_DRAIN_GRACE_SECONDS",
            "value": str(spec.session.drainGracePeriodSeconds),
        },
        # Explicitly pin security-critical runner flags in container.env so tenant secretRefs
        # (envFrom) can never inject VOICEPLANE_DEV=true or disable auth / auto-exit.
        {"name": "VOICEPLANE_DEV", "value": "false"},
        {"name": "VOICEPLANE_RUNNER_INSECURE_DEV", "value": "false"},
        {"name": "VOICEPLANE_AUTO_EXIT", "value": "true"},
    ]

    if internal_auth_secret:
        # C1: the pod gets keys derived for its own name only, never the master secret.
        # A tenant reading these can only sign for (and be commanded as) this one pod.
        env_list.append(
            {
                "name": "VOICEPLANE_RUNNER_COMMAND_KEY",
                "value": runner_command_key(internal_auth_secret, namespace, pod_name),
            }
        )
        env_list.append(
            {
                "name": "VOICEPLANE_RUNNER_CALLBACK_KEY",
                "value": runner_callback_key(internal_auth_secret, namespace, pod_name),
            }
        )

    if spec.observability.enableOtel:
        otlp = spec.observability.otlpEndpoint or default_otlp_endpoint
        if otlp:
            env_list.append({"name": "OTEL_EXPORTER_OTLP_ENDPOINT", "value": otlp})
            env_list.append({"name": "OTEL_SERVICE_NAME", "value": f"voiceplane-{agent_name}"})

    user_env_names = {
        env_var.name for env_var in spec.env if not _is_reserved_env(env_var.name)
    }
    for cache_key, cache_val in _DEFAULT_CACHE_ENV:
        if cache_key not in user_env_names:
            env_list.append({"name": cache_key, "value": cache_val})

    for env_var in spec.env:
        if _is_reserved_env(env_var.name):
            continue
        env_list.append({"name": env_var.name, "value": env_var.value})

    raw_secret_refs: list[str | None] = [
        *spec.secretRefs,
        spec.transports.livekit.secretRef,
        spec.transports.daily.secretRef,
        spec.transports.smallwebrtc.secretRef,
        spec.transports.sip.secretRef,
    ]
    deduped_secrets = list(dict.fromkeys(s.strip() for s in raw_secret_refs if s and s.strip()))
    env_from: list[dict[str, Any]] = [
        {"secretRef": {"name": secret_name, "optional": False}}
        for secret_name in deduped_secrets
    ]

    container: dict[str, Any] = {
        "name": "agent",
        "image": resolved_image,
        # M2: "Always" re-checks registry credentials, so a tenant cannot start another
        # tenant's private image just because it is cached on the node.
        "imagePullPolicy": (
            "Always" if force_image_pull_always else spec.imagePullPolicy or "IfNotPresent"
        ),
        "ports": [{"name": "runner", "containerPort": spec.runnerPort, "protocol": "TCP"}],
        "env": env_list,
        "resources": resources,
        "startupProbe": {
            "httpGet": {"path": "/healthz/live", "port": spec.runnerPort},
            "initialDelaySeconds": 1,
            "periodSeconds": 2,
            "failureThreshold": 90,
        },
        "livenessProbe": {
            "httpGet": {"path": "/healthz/live", "port": spec.runnerPort},
            "initialDelaySeconds": 5,
            "periodSeconds": 10,
            "failureThreshold": 3,
        },
        "readinessProbe": {
            "httpGet": {"path": "/healthz/ready", "port": spec.runnerPort},
            "initialDelaySeconds": 2,
            "periodSeconds": 2,
            "failureThreshold": 3,
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "readOnlyRootFilesystem": True,
            "runAsNonRoot": True,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
    }

    if env_from:
        container["envFrom"] = env_from
    if spec.command:
        container["command"] = spec.command
    if spec.args:
        container["args"] = spec.args

    volumes: list[dict[str, Any]] = []
    if spec.codeConfigMap:
        container.setdefault("volumeMounts", []).append(
            {
                "name": "bot-code",
                "mountPath": "/app/bot.py",
                "subPath": "bot.py",
                "readOnly": True,
            }
        )
        volumes.append(
            {
                "name": "bot-code",
                "configMap": {
                    "name": spec.codeConfigMap,
                    "defaultMode": 0o444,
                },
            }
        )

    container.setdefault("volumeMounts", []).append(
        {
            "name": "tmp",
            "mountPath": "/tmp",
        }
    )
    volumes.append(
        {
            "name": "tmp",
            "emptyDir": {"sizeLimit": "512Mi"},
        }
    )

    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "terminationGracePeriodSeconds": spec.session.drainGracePeriodSeconds,
        "securityContext": {
            "runAsNonRoot": True,
            "runAsUser": 10001,
            "runAsGroup": 10001,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "containers": [container],
    }
    if volumes:
        pod_spec["volumes"] = volumes

    pull_secrets = list(
        dict.fromkeys([*(default_image_pull_secrets or []), *spec.imagePullSecrets])
    )
    if pull_secrets:
        pod_spec["imagePullSecrets"] = [{"name": s} for s in pull_secrets]
    if spec.nodeSelector:
        pod_spec["nodeSelector"] = dict(spec.nodeSelector)
    if spec.tolerations:
        pod_spec["tolerations"] = list(spec.tolerations)
    if spec.serviceAccountName:
        # Already checked against the allowlist by validate_tenant_pod_spec().
        pod_spec["serviceAccountName"] = spec.serviceAccountName

    metadata: dict[str, Any] = {
        "name": pod_name,
        "namespace": namespace,
        "labels": {
            LABEL_MANAGED_BY: MANAGED_BY_VALUE,
            LABEL_AGENT: agent_name,
            LABEL_REVISION: revision,
            LABEL_STATE: PodState.PENDING.value,
        },
        "annotations": {
            ANNOTATION_POD_PORT: str(spec.runnerPort),
        },
    }

    if owner_uid:
        metadata["ownerReferences"] = [
            {
                "apiVersion": CRD_API_VERSION,
                "kind": CRD_KIND,
                "name": agent_name,
                "uid": owner_uid,
                "controller": True,
                "blockOwnerDeletion": True,
            }
        ]

    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": metadata,
        "spec": pod_spec,
    }
