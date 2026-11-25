"""Gateway pod listing: pool labels and Kubernetes deletion state."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

from kubernetes_asyncio.client import V1ObjectMeta, V1Pod, V1PodStatus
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
