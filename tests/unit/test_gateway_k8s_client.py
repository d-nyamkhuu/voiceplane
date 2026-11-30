"""Gateway Kubernetes client: agent spec writes, managed ConfigMaps and Secrets, caches and the
secret roll."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from kubernetes_asyncio import client as k8s_client_models
from kubernetes_asyncio.client.exceptions import ApiException
from voiceplane_common.constants import (
    LABEL_AGENT,
    LABEL_MANAGED_BY,
    LABEL_SECRET_TYPE,
    MANAGED_BY_VALUE,
)
from voiceplane_gateway.k8s_client import K8sControlPlane
from voiceplane_gateway.transports.daily import DailyProvisioner, resolve_agent_daily_provisioner

# ---------- field-scoped and generation-checked agent writes ----------


class _FakeCustomApi:
    def __init__(self, obj: dict) -> None:
        self.obj = obj
        self.replaced: list[dict] = []

    async def get_namespaced_custom_object(self, **_kw: object) -> dict:
        import copy

        return copy.deepcopy(self.obj)

    async def replace_namespaced_custom_object(self, **kw: object) -> dict:
        body = kw["body"]
        assert isinstance(body, dict)
        self.replaced.append(body)
        self.obj = {**body, "metadata": {**body["metadata"], "generation": 8}}
        return self.obj


def _control_plane(obj: dict):
    from unittest.mock import MagicMock

    from voiceplane_gateway.k8s_client import K8sControlPlane

    cp = K8sControlPlane(default_namespace="ns")
    cp.connected = True
    cp._core = MagicMock()
    cp._custom = _FakeCustomApi(obj)  # type: ignore[assignment]
    return cp


def _stored_agent(**spec_overrides: object) -> dict:
    from voiceplane_common.crd import VoiceAgentSpec

    spec = VoiceAgentSpec(image="img:1").model_dump(mode="json", exclude_none=True)
    spec.update(spec_overrides)
    return {
        "metadata": {
            "name": "bot",
            "namespace": "ns",
            "resourceVersion": "41",
            "generation": 7,
            "finalizers": ["kopf.zalando.org/KopfFinalizerMarker"],
            "annotations": {"kopf.zalando.org/last-handled-configuration": "{}"},
        },
        "spec": spec,
    }


async def test_mutator_applies_to_latest_spec_and_keeps_metadata() -> None:
    stored = _stored_agent()
    stored["spec"]["scaling"]["maxAgents"] = 9  # a concurrent scale the caller never saw
    cp = _control_plane(stored)
    res = await cp.upsert_agent(
        "bot", namespace="ns", mutate=lambda s: s.model_copy(update={"rolloutNonce": "abcd"})
    )
    assert res.spec.scaling.maxAgents == 9
    assert res.spec.rolloutNonce == "abcd"
    body = cp._custom.replaced[-1]  # type: ignore[union-attr]
    assert body["metadata"]["finalizers"] == ["kopf.zalando.org/KopfFinalizerMarker"]
    assert "kopf.zalando.org/last-handled-configuration" in body["metadata"]["annotations"]
    assert body["metadata"]["resourceVersion"] == "41"


async def test_stale_generation_is_a_conflict() -> None:
    from voiceplane_common.crd import VoiceAgentSpec
    from voiceplane_gateway.k8s_client import AgentSpecConflictError

    cp = _control_plane(_stored_agent())
    with pytest.raises(AgentSpecConflictError):
        await cp.upsert_agent(
            "bot", VoiceAgentSpec(image="img:2"), namespace="ns", expected_generation=6
        )
    res = await cp.upsert_agent(
        "bot", VoiceAgentSpec(image="img:2"), namespace="ns", expected_generation=7
    )
    assert res.spec.image == "img:2"
    assert res.generation == 8


# ---------- one failing agent doesn't stop the secret roll ----------


async def test_secret_roll_continues_past_a_failing_agent() -> None:
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from voiceplane_common.crd import VoiceAgentSpec
    from voiceplane_gateway.k8s_client import SecretRollError, roll_agents_using_secret

    def agent(name: str) -> SimpleNamespace:
        return SimpleNamespace(name=name, spec=VoiceAgentSpec(image="i:1", secretRefs=["keys"]))

    async def upsert(name: str, namespace: str, mutate):  # noqa: ANN001
        if name == "a":
            raise RuntimeError("422 from CEL")
        return SimpleNamespace(spec=mutate(agent(name).spec))

    k8s = SimpleNamespace(
        connected=True,
        get_secret_data=AsyncMock(return_value={"K": "v"}),
        list_agents=AsyncMock(return_value=[agent("a"), agent("b")]),
        upsert_agent=upsert,
        get_agent_code=AsyncMock(return_value=None),
    )
    sessions = SimpleNamespace(record_agent_revision=AsyncMock())
    ctx = SimpleNamespace(k8s=k8s, sessions=sessions)
    with pytest.raises(SecretRollError) as err:
        await roll_agents_using_secret(ctx, "ns", "keys")  # type: ignore[arg-type]
    assert err.value.rolled == ["b"]
    assert set(err.value.failed) == {"a"}


# ---------- k8s_client fresh create body on 404 fallback & scale_agent cache ----------


async def test_upsert_code_cm_secret_and_pull_secret_reset_rv_and_data_on_404_fallback() -> None:
    cp = K8sControlPlane(default_namespace="acme")
    cp.connected = True

    # 1. ConfigMap: attempt 1 reads existing (rv=42) -> replace 409; attempt 2 reads 404 -> create
    cm_existing = k8s_client_models.V1ConfigMap(
        metadata=k8s_client_models.V1ObjectMeta(
            name="voiceplane-code-bot",
            namespace="acme",
            resource_version="42",
            labels={LABEL_MANAGED_BY: MANAGED_BY_VALUE, LABEL_AGENT: "bot", "old": "lbl"},
            annotations={"stale": "ann"},
        ),
        data={"bot.py": "old"},
    )
    cm_create_bodies: list[k8s_client_models.V1ConfigMap] = []

    core = SimpleNamespace(
        read_namespaced_config_map=AsyncMock(side_effect=[cm_existing, ApiException(status=404)]),
        replace_namespaced_config_map=AsyncMock(side_effect=ApiException(status=409)),
        create_namespaced_config_map=AsyncMock(
            side_effect=lambda namespace, body: cm_create_bodies.append(body) or body
        ),
    )
    cp._core = core  # noqa: SLF001
    cp._custom = SimpleNamespace()  # noqa: SLF001

    await cp.upsert_agent_code_configmap("bot", "print(1)\n", namespace="acme")
    assert len(cm_create_bodies) == 1
    assert cm_create_bodies[0].metadata.resource_version is None
    assert "old" not in (cm_create_bodies[0].metadata.labels or {})

    # 2. Secret set: attempt 1 merges old key + sets rv=99 -> 409; attempt 2 404 -> create is clean
    sec_existing = k8s_client_models.V1Secret(
        metadata=k8s_client_models.V1ObjectMeta(
            name="my-sec",
            namespace="acme",
            resource_version="99",
            labels={LABEL_MANAGED_BY: MANAGED_BY_VALUE, LABEL_SECRET_TYPE: "secret-set"},
        ),
        type="Opaque",
        data={"STALE_KEY": base64.b64encode(b"old").decode()},
    )
    sec_create_bodies: list[k8s_client_models.V1Secret] = []
    core.read_namespaced_secret = AsyncMock(side_effect=[sec_existing, ApiException(status=404)])
    core.replace_namespaced_secret = AsyncMock(side_effect=ApiException(status=409))
    core.create_namespaced_secret = AsyncMock(
        side_effect=lambda namespace, body: sec_create_bodies.append(body) or body
    )

    await cp.upsert_secret_set("my-sec", {"NEW_KEY": "val"}, namespace="acme")
    assert len(sec_create_bodies) == 1
    assert sec_create_bodies[0].metadata.resource_version is None
    assert set(sec_create_bodies[0].data.keys()) == {"NEW_KEY"}

    # 3. Image pull secret: attempt 1 sets rv=77 -> 409; attempt 2 404 -> create has rv=None
    pull_existing = k8s_client_models.V1Secret(
        metadata=k8s_client_models.V1ObjectMeta(
            name="pull-sec",
            namespace="acme",
            resource_version="77",
            labels={LABEL_MANAGED_BY: MANAGED_BY_VALUE, LABEL_SECRET_TYPE: "image-pull-secret"},
        ),
        type="kubernetes.io/dockerconfigjson",
        data={".dockerconfigjson": "e30="},
    )
    pull_create_bodies: list[k8s_client_models.V1Secret] = []
    core.read_namespaced_secret = AsyncMock(side_effect=[pull_existing, ApiException(status=404)])
    core.create_namespaced_secret = AsyncMock(
        side_effect=lambda namespace, body: pull_create_bodies.append(body) or body
    )

    await cp.upsert_image_pull_secret(
        "pull-sec", server="ghcr.io", username="u", password="p", namespace="acme"
    )
    assert len(pull_create_bodies) == 1
    assert pull_create_bodies[0].metadata.resource_version is None


async def test_scale_agent_invalidates_agent_cache() -> None:
    cp = K8sControlPlane(default_namespace="acme")
    cp.connected = True
    cp._core = SimpleNamespace()  # noqa: SLF001

    def _crd_obj(min_a: int, max_a: int) -> dict:
        return {
            "metadata": {"name": "bot", "namespace": "acme", "generation": 1},
            "spec": {
                "image": "repo/bot:v1",
                "scaling": {"minAgents": min_a, "maxAgents": max_a},
            },
            "status": {},
        }

    custom = SimpleNamespace(
        get_namespaced_custom_object=AsyncMock(side_effect=[_crd_obj(1, 5), _crd_obj(3, 10)]),
        patch_namespaced_custom_object=AsyncMock(return_value=_crd_obj(3, 10)),
    )
    cp._custom = custom  # noqa: SLF001

    first = await cp.get_agent_cached("bot", namespace="acme")
    assert first is not None and first.spec.scaling.minAgents == 1
    await cp.scale_agent("bot", min_agents=3, max_agents=10, namespace="acme")
    second = await cp.get_agent_cached("bot", namespace="acme")
    assert second is not None and second.spec.scaling.minAgents == 3
    assert custom.get_namespaced_custom_object.await_count == 2


# ---------- resolve_agent_daily_provisioner uses get_agent_cached and raises 503 ----------


async def test_resolve_agent_daily_provisioner_uses_cache_and_raises_503_on_k8s_error() -> None:
    platform_daily = DailyProvisioner(api_key="platform-key")
    k8s_ok = SimpleNamespace(
        connected=True,
        get_agent_cached=AsyncMock(return_value=None),
        get_agent=AsyncMock(side_effect=AssertionError("must use get_agent_cached")),
    )
    ctx_ok = SimpleNamespace(k8s=k8s_ok, daily=platform_daily)
    assert await resolve_agent_daily_provisioner(ctx_ok, "bot", "acme") is platform_daily  # type: ignore[arg-type]
    k8s_ok.get_agent_cached.assert_awaited_once_with("bot", namespace="acme")

    k8s_err = SimpleNamespace(
        connected=True,
        get_agent_cached=AsyncMock(side_effect=RuntimeError("apiserver down")),
    )
    ctx_err = SimpleNamespace(k8s=k8s_err, daily=platform_daily)
    with pytest.raises(HTTPException) as exc:
        await resolve_agent_daily_provisioner(ctx_err, "bot", "acme")  # type: ignore[arg-type]
    assert exc.value.status_code == 503
