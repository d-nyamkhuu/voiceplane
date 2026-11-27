"""The gateway re-creates missing tenant RoleBindings in every tenant namespace at start-up.

Chart 0.2 names the tenant ClusterRoles per release and namespace; tenant namespaces created
under 0.1 still hold bindings to the old (deleted) roles until these are added.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_gateway.k8s_client import K8sControlPlane

SETTINGS = SimpleNamespace(
    gateway_tenant_clusterrole="voiceplane-voiceplane-system-gateway-tenant",
    operator_tenant_clusterrole="voiceplane-voiceplane-system-operator-tenant",
    gateway_service_account="voiceplane-gateway",
    operator_service_account="voiceplane-operator",
    control_plane_namespace="voiceplane-system",
)


def _plane(namespaces: list[str], existing: set[tuple[str, str]]) -> K8sControlPlane:
    plane = K8sControlPlane()
    plane.connected = True
    items = [SimpleNamespace(metadata=SimpleNamespace(name=n)) for n in namespaces]
    plane._core = SimpleNamespace(
        list_namespace=AsyncMock(return_value=SimpleNamespace(items=items))
    )  # type: ignore[assignment]

    async def read(name: str, namespace: str) -> object:
        if (namespace, name) in existing:
            return object()
        raise ApiException(status=404)

    plane._rbac = SimpleNamespace(  # type: ignore[assignment]
        read_namespaced_role_binding=AsyncMock(side_effect=read),
        create_namespaced_role_binding=AsyncMock(),
    )
    return plane


async def test_missing_bindings_are_created_in_every_tenant_namespace() -> None:
    plane = _plane(
        ["org-a", "org-b"],
        existing={("org-b", "voiceplane-voiceplane-system-gateway-tenant")},
    )
    assert await plane.refresh_tenant_role_bindings(SETTINGS) == 2
    plane._core.list_namespace.assert_awaited_once_with(label_selector="voiceplane.io/tenant=true")  # type: ignore[union-attr]
    created = [
        (c.kwargs["namespace"], c.kwargs["body"]["roleRef"]["name"])
        for c in plane._rbac.create_namespaced_role_binding.await_args_list  # type: ignore[union-attr]
    ]
    assert created == [
        ("org-a", "voiceplane-voiceplane-system-gateway-tenant"),
        ("org-a", "voiceplane-voiceplane-system-operator-tenant"),
        ("org-b", "voiceplane-voiceplane-system-operator-tenant"),
    ]


async def test_a_failing_namespace_is_skipped_not_fatal() -> None:
    plane = _plane(["org-a", "org-b"], existing=set())
    plane._rbac.create_namespaced_role_binding.side_effect = [  # type: ignore[union-attr]
        ApiException(status=403, reason="Forbidden"),
        None,
        None,
    ]
    assert await plane.refresh_tenant_role_bindings(SETTINGS) == 1


async def test_disconnected_plane_does_nothing() -> None:
    assert await K8sControlPlane().refresh_tenant_role_bindings(SETTINGS) == 0
