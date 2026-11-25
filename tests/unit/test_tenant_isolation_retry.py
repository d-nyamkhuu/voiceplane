"""Tenant isolation writes retry a lost optimistic-concurrency race (UI e2e finding).

Kubernetes rewrites ResourceQuota/PDB status whenever pods come and go, so the gateway's
read-then-replace of those objects can hit 409 while a warm pool churns; that surfaced as a
502 "Tenant isolation ... could not be verified" on an ordinary agent deploy.
"""

from __future__ import annotations

from typing import Any

import pytest
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_gateway.k8s_client import K8sControlPlane


def _plane(outcomes: list[int | None]) -> tuple[K8sControlPlane, list[int]]:
    k8s = K8sControlPlane()
    k8s.connected = True
    calls: list[int] = []

    async def once(namespace: str, settings: Any) -> None:
        calls.append(1)
        status = outcomes.pop(0)
        if status is not None:
            raise ApiException(status=status, reason="Conflict" if status == 409 else "Error")

    k8s._ensure_tenant_isolation_once = once  # type: ignore[method-assign]
    return k8s, calls


async def test_a_conflict_is_retried_until_the_write_lands() -> None:
    k8s, calls = _plane([409, 409, None])
    await k8s.ensure_tenant_isolation("voiceplane-agents", object())
    assert len(calls) == 3


async def test_other_errors_fail_closed_at_once() -> None:
    k8s, calls = _plane([403, None])
    with pytest.raises(ApiException) as err:
        await k8s.ensure_tenant_isolation("voiceplane-agents", object())
    assert err.value.status == 403
    assert len(calls) == 1


async def test_a_persistent_conflict_still_fails_closed() -> None:
    k8s, calls = _plane([409] * 5)
    with pytest.raises(ApiException):
        await k8s.ensure_tenant_isolation("voiceplane-agents", object())
    assert len(calls) == 5


class _AgentsApi:
    """VoiceAgent CRs whose status the operator keeps rewriting (each read sees a new version)."""

    def __init__(self, conflicts: int) -> None:
        self.conflicts = conflicts
        self.version = 0
        self.replaced: list[dict[str, Any]] = []

    async def get_namespaced_custom_object(self, **kw: Any) -> dict[str, Any]:
        self.version += 1
        return {"metadata": {"name": kw["name"], "resourceVersion": str(self.version)}}

    async def replace_namespaced_custom_object(self, **kw: Any) -> dict[str, Any]:
        if self.conflicts:
            self.conflicts -= 1
            raise ApiException(status=409, reason="Conflict")
        self.replaced.append(kw["body"])
        return kw["body"]


# UI e2e finding: redeploying an agent while its warm pool churned failed with 500 now and then.
async def test_an_agent_update_that_loses_to_a_status_write_is_retried() -> None:
    from voiceplane_common.crd import VoiceAgentSpec

    api = _AgentsApi(conflicts=2)
    k8s = K8sControlPlane()
    k8s.connected = True
    k8s._core = object()
    k8s._custom = api
    k8s._crd_to_agent_response = lambda obj: obj  # type: ignore[method-assign]

    await k8s.upsert_agent("bot", VoiceAgentSpec(image="voiceplane/runner-base:dev"), "ns")
    assert len(api.replaced) == 1
    # The landing write carries the version read on its own attempt, not a stale one.
    assert api.replaced[0]["metadata"]["resourceVersion"] == "3"
