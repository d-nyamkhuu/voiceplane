"""Integration tests for OAuth2/Local Auth, Users RBAC, API Key CRUD, and AI Providers."""

from __future__ import annotations

import fakeredis.aioredis
import httpx
import pytest
from pipecat_k8s_common.crd import PipecatAgentSpec, PoolCounts, compute_revision
from pipecat_k8s_common.models import AgentResponse, SecretSetSummary
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.main import create_gateway_app


class InMemoryK8s(K8sControlPlane):
    def __init__(self) -> None:
        super().__init__(default_namespace="pipecat-agents")
        self.connected = True
        self.agents: dict[str, AgentResponse] = {}
        self.secrets: dict[str, dict[str, str]] = {}

    async def list_agents(self, namespace: str | None = None) -> list[AgentResponse]:
        return list(self.agents.values())

    async def get_agent(self, name: str, namespace: str | None = None) -> AgentResponse | None:
        return self.agents.get(name)

    async def upsert_agent(
        self, name: str, spec: PipecatAgentSpec, namespace: str | None = None
    ) -> AgentResponse:
        resp = AgentResponse(
            name=name,
            namespace=namespace or self.default_namespace,
            revision=compute_revision(spec),
            phase="Ready",
            spec=spec,
            counts=PoolCounts(),
        )
        self.agents[name] = resp
        return resp

    async def list_pods(self, agent_name: str | None = None, namespace: str | None = None):
        return []

    async def list_secrets(self, namespace: str | None = None) -> list[SecretSetSummary]:
        return [
            SecretSetSummary(
                name=k, namespace=self.default_namespace, type="Opaque", keys=sorted(v.keys())
            )
            for k, v in self.secrets.items()
        ]

    async def upsert_secret_set(
        self, name: str, data: dict[str, str], namespace: str | None = None
    ) -> SecretSetSummary:
        merged = dict(self.secrets.get(name, {}))
        merged.update(data)
        self.secrets[name] = merged
        return SecretSetSummary(
            name=name,
            namespace=self.default_namespace,
            type="Opaque",
            keys=sorted(merged.keys()),
        )


@pytest.mark.asyncio
async def test_enforced_auth_rbac_api_keys_oauth2_and_providers(tmp_path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = InMemoryK8s()
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'auth.db'}")
    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="test-jwt-secret-key-32-chars-minimum",
        admin_email="admin@example.com",
        admin_password="super-secret-password",
        oauth2_enabled=True,
        oauth2_provider_name="GitHub",
        oauth2_authorize_url="https://github.com/login/oauth/authorize",
        oauth2_token_url="https://github.com/login/oauth/access_token",
        oauth2_userinfo_url="https://api.github.com/user",
        oauth2_client_id="client-123",
        oauth2_client_secret="secret-456",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )

    app = create_gateway_app(
        settings=settings,
        redis_client=redis,
        k8s_client=k8s,
        session_store=store,
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Auth config advertises enforced mode + OAuth2 provider
            cfg = (await client.get("/auth/config")).json()
            assert cfg["authRequired"] is True
            assert cfg["oauth2Enabled"] is True
            assert cfg["oauth2ProviderName"] == "GitHub"

            # 2. OAuth2 login endpoint generates PKCE + state redirect
            oauth_redir = await client.get("/auth/oauth2/login", follow_redirects=False)
            assert oauth_redir.status_code == 302
            loc = oauth_redir.headers["location"]
            assert "github.com/login/oauth/authorize" in loc
            assert "code_challenge=" in loc
            assert "state=" in loc

            # 3. Unauthenticated private call is rejected with 401
            unauth = await client.get("/v1/agents")
            assert unauth.status_code == 401

            # 4. Local admin login works and returns JWT + cookie
            login = await client.post(
                "/auth/login",
                json={"email": "admin@example.com", "password": "super-secret-password"},
            )
            assert login.status_code == 200
            admin_jwt = login.cookies["__Host-pipecat_session"]
            admin_hdr = {"Authorization": f"Bearer {admin_jwt}"}

            # 5. Admin creates a viewer user -> viewer can read, cannot mutate (403)
            create_viewer = await client.post(
                "/v1/admin/users",
                headers=admin_hdr,
                json={
                    "email": "viewer@example.com",
                    "name": "Read Only",
                    "password": "viewer-password",
                    "role": "viewer",
                },
            )
            assert create_viewer.status_code == 200
            viewer_login = await client.post(
                "/auth/login",
                json={"email": "viewer@example.com", "password": "viewer-password"},
            )
            viewer_jwt = viewer_login.cookies["__Host-pipecat_session"]
            viewer_hdr = {"Authorization": f"Bearer {viewer_jwt}"}

            assert (await client.get("/v1/agents", headers=viewer_hdr)).status_code == 200
            assert (await client.get("/v1/admin/users", headers=viewer_hdr)).status_code == 403
            denied_deploy = await client.post(
                "/v1/agents",
                headers=viewer_hdr,
                json={"name": "bot-1", "spec": {"image": "repo/bot:v1"}},
            )
            assert denied_deploy.status_code == 403

            # 6. Admin creates a private API key & public API key -> verify CRUD + revocation
            priv_key_resp = await client.post(
                "/v1/api-keys",
                headers=admin_hdr,
                json={"name": "ci-deploy", "keyType": "private", "role": "operator"},
            )
            assert priv_key_resp.status_code == 200
            priv_key = priv_key_resp.json()["key"]
            priv_key_id = priv_key_resp.json()["id"]
            assert priv_key.startswith("sk_")

            # Use private API key to deploy an agent
            dep = await client.post(
                "/v1/agents",
                headers={"Authorization": f"Bearer {priv_key}"},
                json={"name": "voice-1", "spec": {"image": "repo/voice:v1"}},
            )
            assert dep.status_code == 200

            # Revoke key -> immediately rejected with 401
            rev = await client.delete(f"/v1/api-keys/{priv_key_id}", headers=admin_hdr)
            assert rev.status_code == 200 and rev.json()["isRevoked"] is True
            after_rev = await client.get(
                "/v1/agents", headers={"Authorization": f"Bearer {priv_key}"}
            )
            assert after_rev.status_code == 401

            # 7. Guided AI Providers (LLM/STT/TTS) writes K8s Secret + binds env/secretRef to agent
            provs_before = (await client.get("/v1/providers", headers=admin_hdr)).json()
            openai_before = next(p for p in provs_before if p["id"] == "openai")
            assert openai_before["configured"] is False

            cfg_resp = await client.post(
                "/v1/providers/configure",
                headers=admin_hdr,
                json={
                    "secretSetName": "ai-provider-secrets",
                    "secrets": {
                        "OPENAI_API_KEY": "sk-live-test",
                        "DEEPGRAM_API_KEY": "dg-live-test",
                        "CARTESIA_API_KEY": "sk-car-test",
                    },
                    "attachToAgent": "voice-1",
                    "agentEnv": {
                        "OPENAI_MODEL": "gpt-4o-mini",
                        "DEEPGRAM_MODEL": "nova-3",
                    },
                },
            )
            assert cfg_resp.status_code == 200
            assert cfg_resp.json()["attachedAgent"] == "voice-1"

            provs_after = (await client.get("/v1/providers", headers=admin_hdr)).json()
            assert next(p for p in provs_after if p["id"] == "openai")["configured"] is True
            assert next(p for p in provs_after if p["id"] == "deepgram")["configured"] is True
            assert next(p for p in provs_after if p["id"] == "cartesia")["configured"] is True

            updated_agent = await k8s.get_agent("voice-1")
            assert updated_agent is not None
            assert "ai-provider-secrets" in updated_agent.spec.secretRefs
            env_map = {e.name: e.value for e in updated_agent.spec.env}
            assert env_map["OPENAI_MODEL"] == "gpt-4o-mini"
            assert env_map["DEEPGRAM_MODEL"] == "nova-3"

    await redis.aclose()
    await store.close()
