"""Kubernetes API wrapper for managing PipecatAgent CRDs, Pods, Secrets, and Log Streams."""

from __future__ import annotations

import base64
import json
import logging
import time
from collections.abc import AsyncIterator
from typing import Any

from kubernetes_asyncio import client, config
from kubernetes_asyncio.client.exceptions import ApiException
from pipecat_k8s_common.constants import (
    ANNOTATION_COOLDOWN_UNTIL,
    ANNOTATION_SESSION_STARTED_AT,
    CRD_API_VERSION,
    CRD_GROUP,
    CRD_KIND,
    CRD_PLURAL,
    CRD_VERSION,
    LABEL_AGENT,
    LABEL_MANAGED_BY,
    LABEL_REVISION,
    LABEL_SECRET_TYPE,
    LABEL_SESSION_ID,
    LABEL_STATE,
    MANAGED_BY_VALUE,
    PodState,
)
from pipecat_k8s_common.crd import PipecatAgentSpec, PoolCounts, compute_revision
from pipecat_k8s_common.models import AgentResponse, PodSummary, SecretSetSummary

logger = logging.getLogger("pipecat_k8s_gateway.k8s")


class K8sControlPlane:
    """Async Kubernetes control-plane client for PipecatAgent CRDs, Pods, and Secrets."""

    def __init__(self, default_namespace: str = "pipecat-agents") -> None:
        self.default_namespace = default_namespace
        self._core: client.CoreV1Api | None = None
        self._custom: client.CustomObjectsApi | None = None
        self._networking: client.NetworkingV1Api | None = None
        self._api_client: client.ApiClient | None = None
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
        self._api_client = client.ApiClient()
        self._core = client.CoreV1Api(self._api_client)
        self._custom = client.CustomObjectsApi(self._api_client)
        self._networking = client.NetworkingV1Api(self._api_client)
        self.connected = True

    async def close(self) -> None:
        if self._api_client is not None:
            await self._api_client.close()

    def _require_connected(self) -> tuple[client.CoreV1Api, client.CustomObjectsApi]:
        if not self.connected or self._core is None or self._custom is None:
            raise RuntimeError("Kubernetes client is not connected")
        return self._core, self._custom

    # ---------- Agents (PipecatAgent CRD) ----------

    def _crd_to_agent_response(self, obj: dict[str, Any]) -> AgentResponse:
        meta = obj.get("metadata", {})
        spec = PipecatAgentSpec.model_validate(obj.get("spec", {}))
        status = obj.get("status") or {}
        counts = PoolCounts.model_validate(status.get("counts") or {})
        return AgentResponse(
            name=meta["name"],
            namespace=meta.get("namespace", self.default_namespace),
            revision=status.get("currentRevision") or compute_revision(spec),
            phase=status.get("phase") or "Pending",
            spec=spec,
            counts=counts,
            createdAt=meta.get("creationTimestamp"),
        )

    async def list_agents(self, namespace: str | None = None) -> list[AgentResponse]:
        _, custom = self._require_connected()
        ns = namespace or self.default_namespace
        if ns == "*":
            res = await custom.list_cluster_custom_object(
                group=CRD_GROUP, version=CRD_VERSION, plural=CRD_PLURAL
            )
        else:
            res = await custom.list_namespaced_custom_object(
                group=CRD_GROUP, version=CRD_VERSION, namespace=ns, plural=CRD_PLURAL
            )
        return [self._crd_to_agent_response(item) for item in res.get("items", [])]

    async def get_agent(self, name: str, namespace: str | None = None) -> AgentResponse | None:
        _, custom = self._require_connected()
        ns = namespace or self.default_namespace
        try:
            obj = await custom.get_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=ns,
                plural=CRD_PLURAL,
                name=name,
            )
            return self._crd_to_agent_response(obj)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    async def upsert_agent(
        self, name: str, spec: PipecatAgentSpec, namespace: str | None = None
    ) -> AgentResponse:
        _, custom = self._require_connected()
        ns = namespace or self.default_namespace
        body = {
            "apiVersion": CRD_API_VERSION,
            "kind": CRD_KIND,
            "metadata": {"name": name, "namespace": ns},
            "spec": spec.model_dump(mode="json", exclude_none=True),
        }
        try:
            existing = await custom.get_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=ns,
                plural=CRD_PLURAL,
                name=name,
            )
            body["metadata"]["resourceVersion"] = existing["metadata"]["resourceVersion"]
            updated = await custom.replace_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=ns,
                plural=CRD_PLURAL,
                name=name,
                body=body,
            )
            return self._crd_to_agent_response(updated)
        except ApiException as exc:
            if exc.status != 404:
                raise
            created = await custom.create_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=ns,
                plural=CRD_PLURAL,
                body=body,
            )
            return self._crd_to_agent_response(created)

    async def scale_agent(
        self, name: str, min_agents: int, max_agents: int, namespace: str | None = None
    ) -> AgentResponse | None:
        _, custom = self._require_connected()
        ns = namespace or self.default_namespace
        try:
            patched = await custom.patch_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=ns,
                plural=CRD_PLURAL,
                name=name,
                body={"spec": {"scaling": {"minAgents": min_agents, "maxAgents": max_agents}}},
                _content_type="application/merge-patch+json",
            )
            return self._crd_to_agent_response(patched)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    @staticmethod
    def code_configmap_name(agent_name: str) -> str:
        return f"pipecat-code-{agent_name}"[:63].rstrip("-")

    async def get_agent_uid(self, name: str, namespace: str | None = None) -> str | None:
        _, custom = self._require_connected()
        ns = namespace or self.default_namespace
        try:
            obj = await custom.get_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=ns,
                plural=CRD_PLURAL,
                name=name,
            )
            return str((obj.get("metadata") or {}).get("uid") or "") or None
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    async def upsert_agent_code_configmap(
        self,
        agent_name: str,
        code: str,
        namespace: str | None = None,
        owner_uid: str | None = None,
    ) -> str:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        cm_name = self.code_configmap_name(agent_name)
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
        body = client.V1ConfigMap(
            metadata=client.V1ObjectMeta(
                name=cm_name,
                namespace=ns,
                labels={
                    LABEL_MANAGED_BY: MANAGED_BY_VALUE,
                    LABEL_AGENT: agent_name,
                    "pipecat.ai/component": "agent-code",
                },
                owner_references=owner_refs,
            ),
            data={"bot.py": code},
        )
        try:
            existing = await core.read_namespaced_config_map(name=cm_name, namespace=ns)
            labels = (existing.metadata.labels or {}) if existing.metadata else {}
            if labels.get(LABEL_MANAGED_BY) != MANAGED_BY_VALUE:
                raise PermissionError(
                    f"Refusing to overwrite unmanaged ConfigMap '{cm_name}' in '{ns}'"
                )
            if not owner_refs and existing.metadata and existing.metadata.owner_references:
                body.metadata.owner_references = existing.metadata.owner_references
            await core.replace_namespaced_config_map(name=cm_name, namespace=ns, body=body)
        except ApiException as exc:
            if exc.status != 404:
                raise
            await core.create_namespaced_config_map(namespace=ns, body=body)
        return cm_name

    async def attach_code_configmap_owner(
        self, agent_name: str, owner_uid: str, namespace: str | None = None
    ) -> None:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        cm_name = self.code_configmap_name(agent_name)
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
        try:
            await core.patch_namespaced_config_map(name=cm_name, namespace=ns, body=patch)
        except ApiException as exc:
            if exc.status != 404:
                raise

    async def get_agent_code(
        self, agent_name: str, namespace: str | None = None
    ) -> tuple[str, str] | None:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        cm_name = self.code_configmap_name(agent_name)
        try:
            cm = await core.read_namespaced_config_map(name=cm_name, namespace=ns)
            code = (cm.data or {}).get("bot.py")
            if code is None:
                return None
            return cm_name, code
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    async def delete_agent_code_configmap(
        self, agent_name: str, namespace: str | None = None
    ) -> bool:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        cm_name = self.code_configmap_name(agent_name)
        try:
            existing = await core.read_namespaced_config_map(name=cm_name, namespace=ns)
            labels = (existing.metadata.labels or {}) if existing.metadata else {}
            if labels.get(LABEL_MANAGED_BY) != MANAGED_BY_VALUE:
                return False
            await core.delete_namespaced_config_map(name=cm_name, namespace=ns)
            return True
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise

    async def delete_agent(self, name: str, namespace: str | None = None) -> bool:
        _, custom = self._require_connected()
        ns = namespace or self.default_namespace
        try:
            await custom.delete_namespaced_custom_object(
                group=CRD_GROUP,
                version=CRD_VERSION,
                namespace=ns,
                plural=CRD_PLURAL,
                name=name,
            )
            # Explicitly clean up managed bot.py ConfigMap in addition to K8s ownerReferences GC
            await self.delete_agent_code_configmap(name, namespace=ns)
            return True
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise

    # ---------- Pods & Logs ----------

    async def list_pods(
        self, agent_name: str | None = None, namespace: str | None = None
    ) -> list[PodSummary]:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        selector = f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE}"
        if agent_name:
            selector = f"{LABEL_AGENT}={agent_name},{selector}"
        if ns == "*":
            pod_list = await core.list_pod_for_all_namespaces(label_selector=selector)
        else:
            pod_list = await core.list_namespaced_pod(namespace=ns, label_selector=selector)
        summaries: list[PodSummary] = []
        for pod in pod_list.items:
            d = pod.to_dict()
            meta = d.get("metadata") or {}
            labels = meta.get("labels") or {}
            status = d.get("status") or {}
            spec = d.get("spec") or {}
            conditions = status.get("conditions") or []
            ready = any(
                c.get("type") == "Ready" and c.get("status") == "True" for c in conditions
            )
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
                )
            )
        return summaries

    async def patch_pod_state(
        self,
        pod_name: str,
        state: PodState,
        namespace: str | None = None,
        session_id: str | None = None,
        cooldown_until: float | None = None,
    ) -> None:
        if not self.connected or self._core is None:
            return
        ns = namespace or self.default_namespace
        labels: dict[str, str | None] = {LABEL_STATE: state.value}
        annotations: dict[str, str | None] = {}
        if state == PodState.ACTIVE and session_id:
            labels[LABEL_SESSION_ID] = session_id
            annotations[ANNOTATION_SESSION_STARTED_AT] = str(time.time())
            annotations["cluster-autoscaler.kubernetes.io/safe-to-evict"] = "false"
        elif state == PodState.DRAINING:
            annotations["cluster-autoscaler.kubernetes.io/safe-to-evict"] = "false"
        elif state in (PodState.WARM, PodState.TERMINATED):
            labels[LABEL_SESSION_ID] = None
            annotations["cluster-autoscaler.kubernetes.io/safe-to-evict"] = "true"
        if cooldown_until is not None:
            annotations[ANNOTATION_COOLDOWN_UNTIL] = str(cooldown_until)

        body: dict[str, Any] = {"metadata": {"labels": labels}}
        if annotations:
            body["metadata"]["annotations"] = annotations
        try:
            await self._core.patch_namespaced_pod(name=pod_name, namespace=ns, body=body)
        except ApiException as exc:
            if exc.status != 404:
                logger.warning("Failed to patch pod %s/%s state: %s", ns, pod_name, exc)

    async def stream_pod_logs(
        self,
        pod_name: str,
        namespace: str | None = None,
        tail_lines: int = 200,
        follow: bool = False,
    ) -> AsyncIterator[str]:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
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
        if ns == "*":
            res = await core.list_secret_for_all_namespaces(label_selector=selector)
        else:
            res = await core.list_namespaced_secret(namespace=ns, label_selector=selector)
        from pipecat_k8s_gateway.auth_service import is_reserved_system_namespace

        attachable_types = {"Opaque", "kubernetes.io/dockerconfigjson"}
        items: list[SecretSetSummary] = []
        for s in res.items:
            secret_ns = s.metadata.namespace or ""
            if is_reserved_system_namespace(secret_ns):
                continue
            secret_type = s.type or "Opaque"
            managed = self._is_managed_secret(s)
            if include_external and not managed and secret_type not in attachable_types:
                continue
            created = s.metadata.creation_timestamp
            items.append(
                SecretSetSummary(
                    name=s.metadata.name,
                    namespace=secret_ns,
                    type=secret_type,
                    keys=sorted((s.data or {}).keys()),
                    createdAt=created.isoformat() if created else None,
                    managed=managed,
                )
            )
        items.sort(key=lambda item: (not item.managed, item.namespace, item.name))
        return items

    async def upsert_secret_set(
        self, name: str, data: dict[str, str], namespace: str | None = None
    ) -> SecretSetSummary:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        encoded = {
            k: base64.b64encode(v.encode("utf-8")).decode("ascii")
            for k, v in data.items()
        }
        secret_body = client.V1Secret(
            metadata=client.V1ObjectMeta(
                name=name,
                namespace=ns,
                labels={
                    LABEL_MANAGED_BY: MANAGED_BY_VALUE,
                    LABEL_SECRET_TYPE: "secret-set",
                },
            ),
            type="Opaque",
            data=encoded,
        )
        try:
            existing = await core.read_namespaced_secret(name=name, namespace=ns)
            if not self._is_managed_secret(existing):
                raise PermissionError(
                    f"Secret '{name}' in '{ns}' is not managed by pipecat-k8s-operator"
                )
            merged = dict(existing.data or {})
            merged.update(encoded)
            secret_body.data = merged
            updated = await core.replace_namespaced_secret(
                name=name, namespace=ns, body=secret_body
            )
            return SecretSetSummary(
                name=updated.metadata.name,
                namespace=updated.metadata.namespace,
                type=updated.type or "Opaque",
                keys=sorted((updated.data or {}).keys()),
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
            created = await core.create_namespaced_secret(namespace=ns, body=secret_body)
            return SecretSetSummary(
                name=created.metadata.name,
                namespace=created.metadata.namespace,
                type=created.type or "Opaque",
                keys=sorted((created.data or {}).keys()),
            )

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
        secret_body = client.V1Secret(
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
        try:
            existing = await core.read_namespaced_secret(name=name, namespace=ns)
            if not self._is_managed_secret(existing):
                raise PermissionError(
                    f"Secret '{name}' in '{ns}' is not managed by pipecat-k8s-operator"
                )
            updated = await core.replace_namespaced_secret(
                name=name, namespace=ns, body=secret_body
            )
            return SecretSetSummary(
                name=updated.metadata.name,
                namespace=updated.metadata.namespace,
                type=updated.type or "kubernetes.io/dockerconfigjson",
                keys=[".dockerconfigjson"],
            )
        except ApiException as exc:
            if exc.status != 404:
                raise
            created = await core.create_namespaced_secret(namespace=ns, body=secret_body)
            return SecretSetSummary(
                name=created.metadata.name,
                namespace=created.metadata.namespace,
                type=created.type or "kubernetes.io/dockerconfigjson",
                keys=[".dockerconfigjson"],
            )

    async def delete_secret(self, name: str, namespace: str | None = None) -> bool:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        try:
            existing = await core.read_namespaced_secret(name=name, namespace=ns)
            if not self._is_managed_secret(existing):
                return False
            await core.delete_namespaced_secret(name=name, namespace=ns)
            return True
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise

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

    async def get_secret(
        self, name: str, namespace: str | None = None
    ) -> SecretSetSummary | None:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        try:
            s = await core.read_namespaced_secret(name=name, namespace=ns)
            if not self._is_managed_secret(s):
                return None
            created = s.metadata.creation_timestamp
            return SecretSetSummary(
                name=s.metadata.name,
                namespace=s.metadata.namespace,
                type=s.type or "Opaque",
                keys=sorted((s.data or {}).keys()),
                createdAt=created.isoformat() if created else None,
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    async def ensure_namespace(self, name: str) -> None:
        """Create a Kubernetes Namespace for a multi-tenant project if it does not exist."""
        if not self.connected or self._core is None:
            return
        try:
            await self._core.read_namespace(name=name)
        except ApiException as exc:
            if exc.status != 404:
                raise
            body = client.V1Namespace(
                metadata=client.V1ObjectMeta(
                    name=name, labels={LABEL_MANAGED_BY: MANAGED_BY_VALUE}
                )
            )
            await self._core.create_namespace(body=body)

    async def ensure_project_network_policy(
        self, namespace: str, gateway_namespace: str = "pipecat-system"
    ) -> None:
        """Apply default ingress + egress isolation NetworkPolicy inside a tenant namespace."""
        if not self.connected or self._networking is None:
            return
        policy_name = "pipecat-agents-isolation"
        policy_body = client.V1NetworkPolicy(
            metadata=client.V1ObjectMeta(
                name=policy_name,
                namespace=namespace,
                labels={LABEL_MANAGED_BY: MANAGED_BY_VALUE},
            ),
            spec=client.V1NetworkPolicySpec(
                pod_selector=client.V1LabelSelector(
                    match_labels={LABEL_MANAGED_BY: MANAGED_BY_VALUE}
                ),
                policy_types=["Ingress", "Egress"],
                ingress=[
                    client.V1NetworkPolicyIngressRule(
                        _from=[
                            client.V1NetworkPolicyPeer(
                                namespace_selector=client.V1LabelSelector(
                                    match_labels={"kubernetes.io/metadata.name": gateway_namespace}
                                ),
                                pod_selector=client.V1LabelSelector(
                                    match_labels={"app.kubernetes.io/component": "gateway"}
                                ),
                            )
                        ]
                    )
                ],
                egress=[
                    # DNS resolution
                    client.V1NetworkPolicyEgressRule(
                        ports=[
                            client.V1NetworkPolicyPort(protocol="UDP", port=53),
                            client.V1NetworkPolicyPort(protocol="TCP", port=53),
                        ]
                    ),
                    # Gateway callback & LiveKit internal media/signaling (NOT Redis)
                    client.V1NetworkPolicyEgressRule(
                        to=[
                            client.V1NetworkPolicyPeer(
                                namespace_selector=client.V1LabelSelector(
                                    match_labels={"kubernetes.io/metadata.name": gateway_namespace}
                                ),
                                pod_selector=client.V1LabelSelector(
                                    match_expressions=[
                                        client.V1LabelSelectorRequirement(
                                            key="app.kubernetes.io/component",
                                            operator="In",
                                            values=[
                                                "gateway",
                                                "livekit",
                                                "coturn",
                                                "livekit-sip",
                                                "moq-relay",
                                            ],
                                        )
                                    ]
                                ),
                            )
                        ]
                    ),
                    # External LLM/STT/TTS APIs while blocking private/RFC1918 & cloud metadata IPs
                    client.V1NetworkPolicyEgressRule(
                        to=[
                            client.V1NetworkPolicyPeer(
                                ip_block=client.V1IPBlock(
                                    cidr="0.0.0.0/0",
                                    _except=[
                                        "10.0.0.0/8",
                                        "172.16.0.0/12",
                                        "192.168.0.0/16",
                                        "169.254.0.0/16",
                                        "127.0.0.0/8",
                                    ],
                                )
                            )
                        ]
                    ),
                ],
            ),
        )
        try:
            await self._networking.read_namespaced_network_policy(
                name=policy_name, namespace=namespace
            )
        except ApiException as exc:
            if exc.status != 404:
                logger.warning(
                    "Failed reading NetworkPolicy in namespace %s: %s", namespace, exc
                )
                return
            try:
                await self._networking.create_namespaced_network_policy(
                    namespace=namespace, body=policy_body
                )
            except ApiException as create_exc:
                logger.warning(
                    "Failed creating NetworkPolicy in namespace %s: %s", namespace, create_exc
                )

    async def delete_secret_key(
        self, name: str, key: str, namespace: str | None = None
    ) -> bool:
        core, _ = self._require_connected()
        ns = namespace or self.default_namespace
        try:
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
        except ApiException as exc:
            if exc.status == 404:
                return False
            raise
