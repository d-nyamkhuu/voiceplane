"""Regression tests for multi-tenant RBAC, cross-org isolation, and scoped API keys."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import fakeredis.aioredis
import httpx
import pytest
from pipecat_k8s_common.crd import PipecatAgentSpec, compute_revision
from pipecat_k8s_common.models import AgentResponse, PoolCounts, SecretSetSummary
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.main import create_gateway_app


class _MultiTenantK8s:
    connected = True

    def __init__(self) -> None:
        self.agents: dict[tuple[str, str], AgentResponse] = {}
        self.secrets: dict[tuple[str, str], SecretSetSummary] = {}

    async def upsert_agent(
        self, name: str, spec: PipecatAgentSpec, namespace: str = "pipecat-agents"
    ) -> AgentResponse:
        rev = compute_revision(spec)
        item = AgentResponse(
            name=name,
            namespace=namespace,
            revision=rev,
            phase="Ready",
            spec=spec,
            counts=PoolCounts(warm=1, total=1),
        )
        self.agents[(namespace, name)] = item
        return item

    async def get_agent(self, name: str, namespace: str = "pipecat-agents") -> AgentResponse | None:
        return self.agents.get((namespace, name))

    async def list_agents(self, namespace: str = "pipecat-agents") -> list[AgentResponse]:
        if namespace == "*":
            return list(self.agents.values())
        return [a for (ns, _), a in self.agents.items() if ns == namespace]

    async def list_pods(self, agent_name: str | None = None, namespace: str = "pipecat-agents"):
        return []

    async def get_secret(
        self, name: str, namespace: str = "pipecat-agents"
    ) -> SecretSetSummary | None:
        return self.secrets.get((namespace, name))

    async def list_secrets(
        self, namespace: str = "pipecat-agents", include_external: bool = False
    ) -> list[SecretSetSummary]:
        return [s for (ns, _), s in self.secrets.items() if ns == namespace]


class _FakeLiveKit:
    def __init__(self) -> None:
        self.stopped_egress_ids: list[str] = []

    async def stop_room_recording(self, egress_id: str) -> dict[str, Any]:
        self.stopped_egress_ids.append(egress_id)
        return {"egress_id": egress_id, "status": "EGRESS_COMPLETE"}


@pytest.mark.asyncio
async def test_multitenant_isolation_regression_suite(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = _MultiTenantK8s()
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'mt.db'}")
    await store.init_db()

    # Seed two organizations with DUPLICATE agent name 'voice-bot'
    await k8s.upsert_agent("voice-bot", PipecatAgentSpec(image="repo/a:v1"), namespace="team-a")
    await k8s.upsert_agent("voice-bot", PipecatAgentSpec(image="repo/b:v1"), namespace="team-b")
    k8s.secrets[("team-a", "ai-keys")] = SecretSetSummary(
        name="ai-keys", namespace="team-a", type="Opaque", keys=["OPENAI_API_KEY"]
    )

    # Create keys: sysadmin key, team-a admin/operator/viewer keys, team-a scoped public key
    sys_key = await store.create_api_key(
        name="sys-root", key_type="private", role="system_admin", allowed_namespaces=["*"]
    )
    a_admin_key = await store.create_api_key(
        name="team-a-admin", key_type="private", role="admin", allowed_namespaces=["team-a"]
    )
    a_viewer_key = await store.create_api_key(
        name="team-a-viewer", key_type="private", role="viewer", allowed_namespaces=["team-a"]
    )
    a_public_key = await store.create_api_key(
        name="team-a-pub", key_type="public", role="operator", allowed_namespaces=["team-a"]
    )
    multi_org_key = await store.create_api_key(
        name="multi-org",
        key_type="private",
        role="admin",
        allowed_namespaces=["team-a", "team-b"],
    )

    # Seed sessions: 10 in team-b (newer), 2 in team-a (older) to test SQL LIMIT starvation
    sess_a = await store.create_session(
        session_id="sess-a-1",
        agent_name="voice-bot",
        namespace="team-a",
        pod_name="pod-a-1",
        revision="rev1",
        transport="livekit",
        metadata={"roomName": "team-a-room-1"},  # Note: NO egressIds key!
    )
    assert sess_a.sessionId == "sess-a-1"
    for i in range(6):
        await store.create_session(
            session_id=f"sess-b-{i}",
            agent_name="voice-bot",
            namespace="team-b",
            pod_name=f"pod-b-{i}",
            revision="rev1",
            transport="livekit",
            metadata={"roomName": f"team-b-room-{i}", "egressIds": [f"EG_TEAM_B_{i}"]},
        )

    # Create org-scoped webhook in team-a and cluster-wide webhook
    await store.create_webhook(
        name="team-a-hook",
        url="https://hooks.example.com/a",
        events=["session.started"],
        namespace="team-a",
    )
    await store.create_webhook(
        name="global-hook",
        url="https://hooks.example.com/global",
        events=["session.started"],
        namespace="*",
    )

    # M12: tenant operations only target registered projects
    await store.create_project(name="team-a", namespace="team-a")
    await store.create_project(name="team-b", namespace="team-b")

    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="mt-jwt-secret-32-chars-minimum-ok",
        session_token_secret="mt-session-secret-32-chars-minimum",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=k8s, session_store=store
    )

    async with app.router.lifespan_context(app):
        fake_lk = _FakeLiveKit()
        app.state.ctx.livekit = fake_lk

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            h_a_admin = {"Authorization": f"Bearer {a_admin_key.key}"}
            h_a_viewer = {"Authorization": f"Bearer {a_viewer_key.key}"}
            h_a_pub = {"Authorization": f"Bearer {a_public_key.key}"}
            h_sys = {"Authorization": f"Bearer {sys_key.key}"}

            # BUG 1: Cross-tenant recording stop bypass (session has NO egressIds) -> MUST 404
            r_rec = await client.post(
                "/v1/sessions/sess-a-1/recording/EG_TEAM_B_0/stop",
                headers=h_a_admin,
            )
            assert r_rec.status_code == 404
            assert fake_lk.stopped_egress_ids == []

            # BUG 2: pcc_list_api_keys must NOT leak system_admin or multi-org keys to team-a
            r_keys = await client.get("/v1/organizations/team-a/apiKeys", headers=h_a_admin)
            assert r_keys.status_code == 200
            returned_ids = {k["id"] for k in r_keys.json()["apiKeys"]}
            assert sys_key.id not in returned_ids
            assert multi_org_key.id not in returned_ids
            assert a_admin_key.id in returned_ids
            assert a_public_key.id in returned_ids

            # BUG 3: pcc_get_secret_set must reject viewer with 403
            r_sec_v = await client.get(
                "/v1/organizations/team-a/secrets/ai-keys", headers=h_a_viewer
            )
            assert r_sec_v.status_code == 403
            r_sec_a = await client.get(
                "/v1/organizations/team-a/secrets/ai-keys", headers=h_a_admin
            )
            assert r_sec_a.status_code == 200

            # BUG 4: pcc_agent_profiles must enforce org access (team-a cannot query team-b)
            r_prof = await client.get("/v1/organizations/team-b/agent-profiles", headers=h_a_admin)
            assert r_prof.status_code == 403

            # BUG 5: Single-org scoped key without ?namespace= auto-targets team-a
            r_ag = await client.get("/v1/agents", headers=h_a_admin)
            assert r_ag.status_code == 200
            assert len(r_ag.json()) == 1
            assert r_ag.json()[0]["namespace"] == "team-a"

            # BUG 6: SQL LIMIT starvation in GET /v1/sessions (team-b has 6 newer sessions, limit=3)
            r_sess = await client.get("/v1/sessions?limit=3", headers=h_a_admin)
            assert r_sess.status_code == 200
            ids = [s["sessionId"] for s in r_sess.json()]
            assert ids == ["sess-a-1"]

            # BUG 7: Reserved system namespace rejected on read & webhook endpoints
            assert (
                await client.get("/v1/agents?namespace=kube-system", headers=h_sys)
            ).status_code == 403
            assert (
                await client.post(
                    "/v1/webhooks",
                    headers=h_sys,
                    json={
                        "name": "bad",
                        "url": "https://hooks.example.com/bad",
                        "namespace": "kube-system",
                    },
                )
            ).status_code == 403

            # BUG 8: Cluster-wide event (namespace="*") must NOT match team-a's org-scoped webhook
            matched_global = await store.list_matching_webhooks("session.started", namespace="*")
            assert [w.name for w in matched_global] == ["global-hook"]
            matched_a = await store.list_matching_webhooks("session.started", namespace="team-a")
            assert {w.name for w in matched_a} == {"team-a-hook", "global-hook"}

            # Org-scoped telephony webhook enforces tenant access & embeds agent.org
            r_wh_bad = await client.post(
                "/v1/public/webhooks/team-b/voice-bot/twilio", headers=h_a_pub
            )
            assert r_wh_bad.status_code == 403
            r_wh_ok = await client.post(
                "/v1/public/webhooks/team-a/voice-bot/twilio", headers=h_a_pub
            )
            assert r_wh_ok.status_code == 200
            assert "voice-bot.team-a" in r_wh_ok.text
            assert "namespace=team-a" in r_wh_ok.text
