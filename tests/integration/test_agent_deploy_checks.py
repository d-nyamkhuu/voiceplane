"""Every agent writer (create, canary, rollback and the Pipecat Cloud compatible route) runs the
same deploy checks: Secret types and the maxAgents quota."""

from __future__ import annotations

import pytest
from gateway_profiles import HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD


@pytest.fixture
def k8s(k8s):
    """Fake cluster whose tenant namespace holds a registry pull Secret and a TLS Secret."""
    k8s.secret_types[("pipecat-agents", "registry-creds")] = "kubernetes.io/dockerconfigjson"
    k8s.secret_types[("pipecat-agents", "tls-cert")] = "kubernetes.io/tls"
    return k8s


# Post-remediation review 2026-11-24, finding B1.
async def test_secret_type_check_on_every_writer(hardened_gateway, asgi_client, login) -> None:
    async with hardened_gateway() as (app, _store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        base = {"image": "img:1"}
        r = await admin.post(
            "/v1/agents", json={"name": "a1", "spec": {**base, "secretRefs": ["registry-creds"]}}
        )
        assert r.status_code == 400
        r = await admin.post("/v1/agents", json={"name": "a1", "spec": base})
        assert r.status_code == 200

        r = await admin.put(
            "/v1/agents/a1/canary",
            json={"weight": 100, "spec": {"image": "img:2", "secretRefs": ["tls-cert"]}},
        )
        assert r.status_code == 400, r.text
        r = await admin.put(
            "/v1/agents/a1/canary",
            json={"weight": 50, "spec": {"image": "img:2", "imagePullSecrets": ["tls-cert"]}},
        )
        assert r.status_code == 400, r.text
        # A rejected canary leaves no revision behind that could be replayed later.
        revs = (await admin.get("/v1/agents/a1/revisions")).json()
        assert all(rv["image"] != "img:2" for rv in revs)

        r = await admin.post(
            "/v1/agents",
            json={
                "name": "a2",
                "spec": {
                    **base,
                    "canary": {
                        "revision": "x",
                        "weight": 100,
                        "image": "img:2",
                        "secretRefs": ["tls-cert"],
                    },
                },
            },
        )
        assert r.status_code == 400, r.text

        r = await admin.post(
            "/v1/organizations/default/services",
            json={"serviceName": "a3", "image": "img:1", "secretSet": "registry-creds"},
        )
        assert r.status_code == 400, r.text
        # A dockerconfigjson Secret is still fine as an image pull secret.
        r = await admin.post(
            "/v1/organizations/default/services",
            json={"serviceName": "a3", "image": "img:1", "imagePullSecretSet": "registry-creds"},
        )
        assert r.status_code == 200, r.text
        revs = (await admin.get("/v1/agents/a3/revisions")).json()
        assert [rv["note"] for rv in revs] == ["Deployed via Pipecat Cloud compatible API"]


# Post-remediation review 2026-11-24, finding B1.
async def test_rollback_revalidates_stored_spec(hardened_gateway, asgi_client, login, k8s) -> None:
    async with hardened_gateway() as (app, _store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        r = await admin.post(
            "/v1/agents", json={"name": "r1", "spec": {"image": "img:1", "secretRefs": ["s1"]}}
        )
        assert r.status_code == 200
        first_rev = r.json()["revision"]
        assert (
            await admin.post("/v1/agents", json={"name": "r1", "spec": {"image": "img:2"}})
        ).status_code == 200

        # "s1" was Opaque when stored; it has since been replaced by a TLS Secret.
        original = k8s.get_secret_type

        async def retyped(name: str, namespace: str) -> str | None:
            return "kubernetes.io/tls" if name == "s1" else await original(name, namespace)

        k8s.get_secret_type = retyped  # type: ignore[method-assign]
        r = await admin.post("/v1/agents/r1/rollback", json={"revision": first_rev})
        assert r.status_code == 400, r.text
        r = await admin.put("/v1/agents/r1/canary", json={"weight": 10, "revision": first_rev})
        assert r.status_code == 400, r.text


# Post-remediation review 2026-11-24, finding B1.
async def test_max_agents_quota_applies_to_compat_route(
    hardened_gateway, asgi_client, login
) -> None:
    async with hardened_gateway() as (app, _store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        for n in ("q1", "q2", "q3"):
            r = await admin.post("/v1/agents", json={"name": n, "spec": {"image": "img:1"}})
            assert r.status_code == 200
        assert (
            await admin.put("/v1/quotas/pipecat-agents", json={"maxAgents": 3})
        ).status_code == 200
        r = await admin.post("/v1/agents", json={"name": "q4", "spec": {"image": "img:1"}})
        assert r.status_code == 429
        r = await admin.post(
            "/v1/organizations/default/services", json={"serviceName": "q5", "image": "img:1"}
        )
        assert r.status_code == 429
        # Updating an existing agent is not blocked by the quota.
        r = await admin.post(
            "/v1/organizations/default/services", json={"serviceName": "q1", "image": "img:9"}
        )
        assert r.status_code == 200
