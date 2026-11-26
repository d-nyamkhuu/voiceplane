"""Which namespaces deleting an organization removes (K8sControlPlane.delete_tenant_namespace).

Only a tenant namespace Voiceplane created itself goes; the chart's admission policy enforces
the same rule on the gateway ServiceAccount.
"""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from kubernetes_asyncio.client import V1Namespace, V1NamespaceStatus, V1ObjectMeta
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_common.constants import LABEL_MANAGED_BY, LABEL_TENANT_NAMESPACE, MANAGED_BY_VALUE
from voiceplane_gateway.k8s_client import K8sControlPlane, NamespaceTerminatingError

OURS = {LABEL_TENANT_NAMESPACE: "true", LABEL_MANAGED_BY: MANAGED_BY_VALUE}
PROTECTED = {"voiceplane-agents", "voiceplane-system"}


class _Core:
    def __init__(self, namespaces: dict[str, V1Namespace]) -> None:
        self.namespaces = namespaces
        self.deleted: list[str] = []

    async def read_namespace(self, name: str) -> V1Namespace:
        if name not in self.namespaces:
            raise ApiException(status=404, reason="Not Found")
        return self.namespaces[name]

    async def delete_namespace(self, name: str) -> SimpleNamespace:
        self.deleted.append(name)
        return SimpleNamespace()


def _ns(name: str, labels: dict[str, str], *, terminating: bool = False) -> V1Namespace:
    return V1Namespace(
        metadata=V1ObjectMeta(
            name=name,
            labels=labels,
            deletion_timestamp=datetime(2026, 11, 26, tzinfo=UTC) if terminating else None,
        ),
        status=V1NamespaceStatus(phase="Terminating" if terminating else "Active"),
    )


def _plane(*namespaces: V1Namespace) -> tuple[K8sControlPlane, _Core]:
    core = _Core({n.metadata.name: n for n in namespaces})
    k8s = K8sControlPlane()
    k8s._core = core
    k8s._custom = object()
    k8s.connected = True
    return k8s, core


async def test_a_namespace_voiceplane_created_is_deleted() -> None:
    k8s, core = _plane(_ns("voiceplane-acme", OURS))
    assert await k8s.delete_tenant_namespace("voiceplane-acme", protected=PROTECTED) is True
    assert core.deleted == ["voiceplane-acme"]
    # Already gone: nothing to do, and that counts as deleted.
    assert await k8s.delete_tenant_namespace("voiceplane-gone", protected=PROTECTED) is True
    assert core.deleted == ["voiceplane-acme"]


@pytest.mark.parametrize(
    ("name", "labels"),
    [
        # Adopted: a platform team's tenant namespace that Voiceplane did not create.
        ("team-owned", {LABEL_TENANT_NAMESPACE: "true", LABEL_MANAGED_BY: "argocd"}),
        ("team-plain", {LABEL_TENANT_NAMESPACE: "true"}),
        # Not a tenant at all.
        ("monitoring", {LABEL_MANAGED_BY: MANAGED_BY_VALUE}),
        # The platform's own namespaces, whatever their labels say.
        ("voiceplane-agents", OURS),
        ("voiceplane-system", OURS),
        ("kube-system", OURS),
    ],
)
async def test_other_namespaces_are_kept(name: str, labels: dict[str, str]) -> None:
    k8s, core = _plane(_ns(name, labels))
    assert await k8s.delete_tenant_namespace(name, protected=PROTECTED) is False
    assert core.deleted == []


async def test_registering_a_namespace_that_is_still_terminating_is_refused() -> None:
    k8s, _ = _plane(_ns("voiceplane-acme", OURS, terminating=True))
    with pytest.raises(NamespaceTerminatingError, match="still being deleted"):
        await k8s.ensure_namespace("voiceplane-acme")
