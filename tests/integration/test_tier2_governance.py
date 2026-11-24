"""Tier 2 verification tests: multi-tenant namespace RBAC, OIDC group sync, webhooks, analytics."""

from __future__ import annotations

import fakeredis.aioredis
import httpx
import pytest
from pipecat_k8s_common.crd import PipecatAgentSpec, PoolCounts, compute_revision
from pipecat_k8s_common.models import AgentResponse
from pipecat_k8s_gateway.auth_service import map_oidc_groups
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_gateway.webhooks import sign_webhook_payload


class _MultiNsK8s(K8sControlPlane):
    def __init__(self) -> None:
        super().__init__(default_namespace="pipecat-agents")
        self.connected = True
        self.namespaces: set[str] = {"pipecat-agents"}
        self.network_policies: set[str] = set()
        self.agents: dict[tuple[str, str], AgentResponse] = {}

    async def ensure_namespace(self, name: str) -> None:
        self.namespaces.add(name)

    async def ensure_project_network_policy(
        self, namespace: str, gateway_namespace: str = "pipecat-system"
    ) -> None:
        self.network_policies.add(namespace)

    async def list_agents(self, namespace: str | None = None) -> list[AgentResponse]:
        ns = namespace or self.default_namespace
        return [a for (a_ns, _), a in self.agents.items() if a_ns == ns]

    async def upsert_agent(
        self, name: str, spec: PipecatAgentSpec, namespace: str | None = None
    ) -> AgentResponse:
        ns = namespace or self.default_namespace
        resp = AgentResponse(
            name=name,
            namespace=ns,
            revision=compute_revision(spec),
            phase="Ready",
            spec=spec,
            counts=PoolCounts(),
        )
        self.agents[(ns, name)] = resp
        return resp

    async def list_pods(self, agent_name: str | None = None, namespace: str | None = None):
        return []

    async def list_secrets(self, namespace: str | None = None):
        return []


def test_oidc_group_to_role_and_namespace_sync() -> None:
    role_map = {"voice-admins": "admin", "sales-ops": "operator", "support-ro": "viewer"}
    ns_map = {"sales-ops": ["team-sales"], "support-ro": ["team-support"]}

    role, nss = map_oidc_groups(["sales-ops", "support-ro"], role_map, ns_map)
    assert role == "operator"
    assert nss == ["team-sales", "team-support"]

    admin_role, admin_nss = map_oidc_groups(["voice-admins", "sales-ops"], role_map, ns_map)
    assert admin_role == "admin"
    assert admin_nss == ["*"]


def test_webhook_hmac_signature_format() -> None:
    headers = sign_webhook_payload(
        "whsec_abc", b'{"event":"session.started"}', timestamp=1700000000
    )
    assert headers["X-Pipecat-Webhook-Timestamp"] == "1700000000"
    assert headers["X-Pipecat-Webhook-Signature"].startswith("sha256=")


@pytest.mark.asyncio
async def test_namespace_rbac_projects_webhooks_and_analytics(tmp_path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = _MultiNsK8s()
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'tier2.db'}")
    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="tier2-jwt-secret-key-32-chars-min",
        admin_email="admin@tier2.local",
        admin_password="password123",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=k8s, session_store=store
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            login = await client.post(
                "/auth/login",
                json={"email": "admin@tier2.local", "password": "password123"},
            )
            admin_hdr = {"Authorization": f"Bearer {login.json()['accessToken']}"}

            # 1. Create two isolated multi-tenant projects (namespaces)
            p1 = await client.post(
                "/v1/projects",
                headers=admin_hdr,
                json={"name": "sales", "namespace": "team-sales"},
            )
            assert p1.status_code == 200
            assert "team-sales" in k8s.namespaces
            assert "team-sales" in k8s.network_policies

            # 2. Create a team-sales scoped operator -> allowed in team-sales, 403 in team-hr!
            u = await client.post(
                "/v1/admin/users",
                headers=admin_hdr,
                json={
                    "email": "sales@tier2.local",
                    "name": "Sales Op",
                    "password": "sales-password",
                    "role": "operator",
                    "allowedNamespaces": ["team-sales"],
                },
            )
            assert u.status_code == 200
            s_login = await client.post(
                "/auth/login",
                json={"email": "sales@tier2.local", "password": "sales-password"},
            )
            sales_hdr = {"Authorization": f"Bearer {s_login.json()['accessToken']}"}

            me = (await client.get("/auth/me", headers=sales_hdr)).json()
            assert me["user"]["allowedNamespaces"] == ["team-sales"]
            assert me["defaultNamespace"] == "pipecat-agents"

            ok_dep = await client.post(
                "/v1/agents",
                headers=sales_hdr,
                json={
                    "name": "sales-bot",
                    "namespace": "team-sales",
                    "spec": {"image": "repo/sales:v1"},
                },
            )
            assert ok_dep.status_code == 200
            assert (
                await client.get("/v1/secrets?namespace=team-sales", headers=sales_hdr)
            ).status_code == 200
            assert (
                await client.get("/v1/providers?namespace=team-sales", headers=sales_hdr)
            ).status_code == 200

            denied_dep = await client.post(
                "/v1/agents",
                headers=sales_hdr,
                json={
                    "name": "hr-bot",
                    "namespace": "team-hr",
                    "spec": {"image": "repo/hr:v1"},
                },
            )
            assert denied_dep.status_code == 403
            assert (
                await client.get("/v1/secrets?namespace=team-hr", headers=sales_hdr)
            ).status_code == 403
            assert (
                await client.get("/v1/providers?namespace=team-hr", headers=sales_hdr)
            ).status_code == 403
            assert (
                await client.patch(
                    "/v1/agents/hr-bot/scale?namespace=team-hr",
                    headers=sales_hdr,
                    json={"minAgents": 1, "maxAgents": 2},
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/v1/public/hr-bot/start?namespace=team-hr",
                    headers=sales_hdr,
                    json={"transport": "livekit"},
                )
            ).status_code == 403

            # 3. Webhook CRUD
            wh = await client.post(
                "/v1/webhooks",
                headers=admin_hdr,
                json={
                    "name": "slack-alerts",
                    "url": "https://hooks.example.com/test",
                    "events": ["session.started", "pool.saturated_429"],
                },
            )
            assert wh.status_code == 200
            assert wh.json()["secret"].startswith("whsec_")
            wh_id = wh.json()["id"]
            assert len((await client.get("/v1/webhooks", headers=admin_hdr)).json()) == 1
            del_wh = await client.delete(f"/v1/webhooks/{wh_id}", headers=admin_hdr)
            assert del_wh.status_code == 200

            # 4. Per-session latency & usage metrics analytics rollup
            await store.create_session(
                "s1", "sales-bot", "team-sales", "pod-1", "rev1", "livekit"
            )
            await store.complete_session(
                "s1",
                status="completed",
                extra_metadata={
                    "ttfbMs": 180,
                    "ttfaMs": 260,
                    "llmTokens": 1200,
                    "ttsChars": 450,
                },
            )
            an = (
                await client.get("/v1/sessions/analytics?namespace=team-sales", headers=sales_hdr)
            ).json()
            assert an["totalSessions"] == 1
            assert an["avgTtfbMs"] == 180.0
            assert an["avgTtfaMs"] == 260.0
            assert an["totalLlmTokens"] == 1200
            assert an["totalTtsChars"] == 450

    await redis.aclose()
    await store.close()
