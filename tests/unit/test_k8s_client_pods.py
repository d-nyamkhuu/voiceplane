"""Gateway pod listing: pool labels and Kubernetes deletion state."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from kubernetes_asyncio.client import V1ObjectMeta, V1Pod, V1PodStatus
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_common.constants import (
    LABEL_AGENT,
    LABEL_MANAGED_BY,
    LABEL_REVISION,
    LABEL_STATE,
    MANAGED_BY_VALUE,
)
from voiceplane_gateway.k8s_client import K8sControlPlane


def _pod(name: str, state: str, deleting: bool) -> V1Pod:
    return V1Pod(
        metadata=V1ObjectMeta(
            name=name,
            namespace="voiceplane-agents",
            labels={
                LABEL_MANAGED_BY: MANAGED_BY_VALUE,
                LABEL_AGENT: "bot",
                LABEL_REVISION: "abc",
                LABEL_STATE: state,
            },
            creation_timestamp=datetime(2026, 11, 25, tzinfo=UTC),
            deletion_timestamp=datetime(2026, 11, 25, 1, tzinfo=UTC) if deleting else None,
        ),
        status=V1PodStatus(phase="Running"),
    )


class _Core:
    def __init__(self, pods: list[V1Pod]) -> None:
        self.pods = pods

    async def list_namespaced_pod(self, namespace: str, label_selector: str) -> SimpleNamespace:
        return SimpleNamespace(items=self.pods)


async def test_list_pods_reports_terminating_pods() -> None:
    k8s = K8sControlPlane()
    k8s._core = _Core(
        [
            _pod("warm-1", "warm", deleting=False),
            _pod("pending-deleted", "pending", deleting=True),
            _pod("draining-deleted", "draining", deleting=True),
        ]
    )
    k8s._custom = object()
    k8s.connected = True

    pods = {p.name: p for p in await k8s.list_pods(namespace="voiceplane-agents")}

    assert pods["warm-1"].terminating is False
    # The pool label is kept as is; the dashboard decides how to show a terminating pod.
    assert (pods["pending-deleted"].state, pods["pending-deleted"].terminating) == ("pending", True)
    assert (pods["draining-deleted"].state, pods["draining-deleted"].terminating) == (
        "draining",
        True,
    )


class _TenantsCore:
    """Two tenant namespaces; the gateway lost its RoleBinding in ``broken`` (403)."""

    def __init__(self, status: int = 403) -> None:
        self.status = status

    async def list_namespace(self, label_selector: str) -> SimpleNamespace:
        names = ["voiceplane-agents", "voiceplane-broken"]
        return SimpleNamespace(
            items=[SimpleNamespace(metadata=V1ObjectMeta(name=n)) for n in names]
        )

    async def list_namespaced_pod(self, namespace: str, label_selector: str) -> SimpleNamespace:
        if namespace == "voiceplane-broken":
            raise ApiException(status=self.status, reason="Forbidden")
        return SimpleNamespace(items=[_pod("warm-1", "warm", deleting=False)])


def _connected(core: object) -> K8sControlPlane:
    k8s = K8sControlPlane()
    k8s._core = core
    k8s._custom = object()
    k8s.connected = True
    return k8s


# UI e2e finding: one tenant namespace without the gateway's RoleBinding made every
# All Organizations page fail with 500.
async def test_cluster_wide_listing_skips_a_tenant_namespace_it_cannot_read() -> None:
    k8s = _connected(_TenantsCore())
    assert [p.name for p in await k8s.list_pods(namespace="*")] == ["warm-1"]

    # A single namespace still reports the refusal, and other errors are never swallowed.
    with pytest.raises(ApiException):
        await k8s.list_pods(namespace="voiceplane-broken")
    with pytest.raises(ApiException):
        await _connected(_TenantsCore(status=500)).list_pods(namespace="*")
