"""Builds Kubernetes Pod manifests for PipecatAgent pool instances."""

from __future__ import annotations

import secrets
from typing import Any

from pipecat_k8s_common.auth import runner_callback_key, runner_command_key
from pipecat_k8s_common.constants import (
    ANNOTATION_POD_PORT,
    LABEL_AGENT,
    LABEL_MANAGED_BY,
    LABEL_REVISION,
    LABEL_STATE,
    MANAGED_BY_VALUE,
    PodState,
)
from pipecat_k8s_common.crd import PipecatAgentSpec
from pipecat_k8s_common.profiles import resolve_resources

_RESERVED_ENV_VARS: frozenset[str] = frozenset(
    {
        "POD_NAME",
        "POD_NAMESPACE",
        "POD_IP",
        "PIPECAT_AGENT_NAME",
        "PIPECAT_REVISION",
        "RUNNER_PORT",
        "PIPECAT_REUSE_POLICY",
        "PIPECAT_INTERNAL_AUTH_SECRET",
        "PIPECAT_REQUIRE_INTERNAL_AUTH",
        "PIPECAT_RUNNER_COMMAND_KEY",
        "PIPECAT_RUNNER_CALLBACK_KEY",
        "PIPECAT_RUNNER_INSECURE_DEV",
    }
)


class PodSpecRejected(ValueError):
    """The tenant-supplied agent spec asks for something the platform does not allow."""


def code_configmap_name(agent_name: str) -> str:
    return f"pipecat-code-{agent_name}"[:63].rstrip("-")


def canary_code_configmap_name(agent_name: str) -> str:
    base = f"pipecat-code-{agent_name}"[:56].rstrip("-")
    return f"{base}-canary"


def validate_tenant_pod_spec(
    agent_name: str,
    spec: PipecatAgentSpec,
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
    allowed_cms = {code_configmap_name(agent_name), canary_code_configmap_name(agent_name)}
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
    spec: PipecatAgentSpec,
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
    """Build a Pod manifest for a single pre-warmed Pipecat agent instance."""
    validate_tenant_pod_spec(
        agent_name,
        spec,
        allowed_service_accounts=allowed_service_accounts,
        allowed_toleration_keys=allowed_toleration_keys,
        allowed_node_selector_keys=allowed_node_selector_keys,
    )
    suffix = secrets.token_hex(3)
    pod_name = f"{agent_name}-{revision[:6]}-{suffix}"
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
        {"name": "PIPECAT_AGENT_NAME", "value": agent_name},
        {"name": "PIPECAT_REVISION", "value": revision},
        {"name": "RUNNER_PORT", "value": str(spec.runnerPort)},
        {"name": "PIPECAT_REUSE_POLICY", "value": spec.scaling.reusePolicy.value},
        {"name": "PIPECAT_IDLE_TIMEOUT_SECONDS", "value": str(spec.session.idleTimeoutSeconds)},
        {
            "name": "PIPECAT_DRAIN_GRACE_SECONDS",
            "value": str(spec.session.drainGracePeriodSeconds),
        },
    ]

    if internal_auth_secret:
        # C1: the pod gets keys derived for its own name only, never the master secret.
        # A tenant reading these can only sign for (and be commanded as) this one pod.
        env_list.append(
            {
                "name": "PIPECAT_RUNNER_COMMAND_KEY",
                "value": runner_command_key(internal_auth_secret, namespace, pod_name),
            }
        )
        env_list.append(
            {
                "name": "PIPECAT_RUNNER_CALLBACK_KEY",
                "value": runner_callback_key(internal_auth_secret, namespace, pod_name),
            }
        )

    if spec.observability.enableOtel:
        otlp = spec.observability.otlpEndpoint or default_otlp_endpoint
        if otlp:
            env_list.append({"name": "OTEL_EXPORTER_OTLP_ENDPOINT", "value": otlp})
            env_list.append({"name": "OTEL_SERVICE_NAME", "value": f"pipecat-{agent_name}"})
            env_list.append({"name": "PIPECAT_ENABLE_TRACING", "value": "true"})

    for env_var in spec.env:
        if env_var.name in _RESERVED_ENV_VARS:
            continue
        env_list.append({"name": env_var.name, "value": env_var.value})

    env_from: list[dict[str, Any]] = [
        {"secretRef": {"name": secret_name, "optional": False}}
        for secret_name in spec.secretRefs
    ]

    container: dict[str, Any] = {
        "name": "agent",
        "image": resolved_image,
        # M2: "Always" re-checks registry credentials, so a tenant cannot start another
        # tenant's private image just because it is cached on the node.
        "imagePullPolicy": "Always" if force_image_pull_always else spec.imagePullPolicy,
        "ports": [{"name": "runner", "containerPort": spec.runnerPort, "protocol": "TCP"}],
        "env": env_list,
        "resources": resources,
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
            "failureThreshold": 30,
        },
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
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

    pod_spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "terminationGracePeriodSeconds": spec.session.drainGracePeriodSeconds,
        "securityContext": {
            "runAsNonRoot": True,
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
                "apiVersion": "pipecat.ai/v1alpha1",
                "kind": "PipecatAgent",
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
