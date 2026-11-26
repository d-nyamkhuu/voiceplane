"""Multi-tenant isolation: namespace RBAC, cross-org access, scoped API keys, privilege
escalation, project deletion revoking grants, and per-tenant LiveKit room names."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

from voiceplane_common.crd import VoiceAgentSpec
from voiceplane_common.state import active_session_key


class _FakeLiveKit:
    def __init__(self) -> None:
        self.stopped_egress_ids: list[str] = []

    async def stop_room_recording(self, egress_id: str) -> dict[str, Any]:
        self.stopped_egress_ids.append(egress_id)
        return {"egress_id": egress_id, "status": "EGRESS_COMPLETE"}


async def test_multitenant_isolation_regression_suite(
    tmp_path: Path, gateway_app, asgi_client, k8s, store
) -> None:
    await store.init_db()

    # Seed two organizations with DUPLICATE agent name 'voice-bot'
    await k8s.upsert_agent("voice-bot", VoiceAgentSpec(image="repo/a:v1"), namespace="team-a")
    await k8s.upsert_agent("voice-bot", VoiceAgentSpec(image="repo/b:v1"), namespace="team-b")
    k8s.secrets[("team-a", "ai-keys")] = {"OPENAI_API_KEY": "sk-team-a"}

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

    app = gateway_app(
        auth_mode="enforced",
        jwt_secret="mt-jwt-secret-32-chars-minimum-ok",
        session_token_secret="mt-session-secret-32-chars-minimum",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )

    async with app.router.lifespan_context(app):
        fake_lk = _FakeLiveKit()
        app.state.ctx.livekit = fake_lk

        async with asgi_client(app) as client:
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

            # BUG 2: /v1/api-keys must NOT leak system_admin or multi-org keys to team-a
            r_keys = await client.get("/v1/api-keys", headers=h_a_admin)
            assert r_keys.status_code == 200
            returned_ids = {k["id"] for k in r_keys.json()}
            assert sys_key.id not in returned_ids
            assert multi_org_key.id not in returned_ids
            assert a_admin_key.id in returned_ids
            assert a_public_key.id in returned_ids

            # BUG 3: native /v1/secrets endpoints must reject viewer with 403
            r_sec_v = await client.get("/v1/secrets?namespace=team-a", headers=h_a_viewer)
            assert r_sec_v.status_code == 403
            r_sec_del_v = await client.delete(
                "/v1/secrets/ai-keys/keys/OPENAI_API_KEY?namespace=team-a", headers=h_a_viewer
            )
            assert r_sec_del_v.status_code == 403
            r_sec_a = await client.get("/v1/secrets?namespace=team-a", headers=h_a_admin)
            assert r_sec_a.status_code == 200

            # BUG 4: cross-tenant namespace queries must enforce org access (team-a vs team-b)
            r_other_ag = await client.get("/v1/agents?namespace=team-b", headers=h_a_admin)
            assert r_other_ag.status_code == 403
            r_other_sec = await client.get("/v1/secrets?namespace=team-b", headers=h_a_admin)
            assert r_other_sec.status_code == 403

            # Removed PCC management shim routes return 404
            assert (await client.get("/v1/organizations", headers=h_sys)).status_code == 404
            assert (
                await client.get("/v1/organizations/team-a/services", headers=h_a_admin)
            ).status_code == 404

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


async def test_namespace_rbac_projects_webhooks_and_analytics(
    tmp_path, gateway_app, asgi_client, login, k8s, store
) -> None:
    app = gateway_app(
        auth_mode="enforced",
        jwt_secret="tier2-jwt-secret-key-32-chars-min",
        admin_email="admin@tier2.local",
        admin_password="password123",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        admin_hdr = await login(client, "admin@tier2.local", "password123")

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
        sales_hdr = await login(client, "sales@tier2.local", "sales-password")

        me = (await client.get("/auth/me", headers=sales_hdr)).json()
        assert me["user"]["allowedNamespaces"] == ["team-sales"]
        assert me["defaultNamespace"] == "voiceplane-agents"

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
        await store.create_session("s1", "sales-bot", "team-sales", "pod-1", "rev1", "livekit")
        await store.complete_session(
            "s1",
            status="completed",
            runner_metrics={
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

        # 5. system_admin cluster-wide view (*) + native /v1/projects
        projs_sys = (await client.get("/v1/projects", headers=admin_hdr)).json()
        assert any(p["name"] == "sales" and p["namespace"] == "team-sales" for p in projs_sys)

        all_agents = await client.get("/v1/agents?namespace=*", headers=admin_hdr)
        assert all_agents.status_code == 200
        assert len(all_agents.json()) == 1

        # Scoped Org Admin cannot use cluster-wide (*) or read audit logs or other orgs
        await client.post(
            "/v1/admin/users",
            headers=admin_hdr,
            json={
                "email": "orgadmin@tier2.local",
                "name": "Sales Org Admin",
                "password": "orgadmin-password",
                "role": "admin",
                "allowedNamespaces": ["team-sales"],
            },
        )
        oa_hdr = await login(client, "orgadmin@tier2.local", "orgadmin-password")

        assert (await client.get("/v1/agents?namespace=*", headers=oa_hdr)).status_code == 403
        assert (await client.get("/v1/audit-logs", headers=oa_hdr)).status_code == 403
        sales_agents = await client.get("/v1/agents?namespace=team-sales", headers=oa_hdr)
        assert sales_agents.status_code == 200
        assert len(sales_agents.json()) == 1
        default_agents = await client.get("/v1/agents?namespace=voiceplane-agents", headers=oa_hdr)
        assert default_agents.status_code == 403


# Security remediation, finding C-3, C-4, H-1, H-2, H-3, H-6, H-7, H-9, H-10.
async def test_rbac_escalation_ssrf_tenancy_proxy_and_cors(
    tmp_path: Path, gateway_app, asgi_client, login, k8s, redis, store
) -> None:
    k8s.secrets[("team-sales", "ai-provider-secrets")] = {
        "OPENAI_API_KEY": "sk-super-secret-do-not-exfiltrate"
    }
    await store.init_db()
    # M12: tenant routes only serve registered projects
    await store.create_project(name="team-sales", namespace="team-sales")
    await store.create_project(name="team-hr", namespace="team-hr")
    app = gateway_app(
        jwt_secret="sec-all-jwt-secret-32-chars-minimum",
        internal_auth_secret="sec-internal-hmac-secret",
        gateway_public_url="https://console.example.com",
        admin_email="sysadmin@sec.local",
        admin_password="SysAdminPassword123!",
        rate_limit_login_rpm=20,
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )

    async with app.router.lifespan_context(app):
        # H-9: default auth_mode must be "enforced"
        assert app.state.ctx.settings.auth_mode == "enforced"
        async with asgi_client(app) as client:
            # H-6: CORS must not reflect evil origin with credentials
            cors_resp = await client.options(
                "/auth/config",
                headers={
                    "Origin": "https://evil.attacker.example",
                    "Access-Control-Request-Method": "GET",
                },
            )
            assert cors_resp.headers.get("access-control-allow-origin") != (
                "https://evil.attacker.example"
            )

            # Login as bootstrap system_admin
            sys_login = await client.post(
                "/auth/login",
                json={"email": "sysadmin@sec.local", "password": "SysAdminPassword123!"},
            )
            assert sys_login.status_code == 200
            sys_id = sys_login.json()["user"]["id"]
            sys_hdr = {"Authorization": f"Bearer {sys_login.cookies['__Host-voiceplane_session']}"}

            # Create scoped org admin, operator, and viewer for team-sales
            for email, role in (
                ("orgadmin@sec.local", "admin"),
                ("salesop@sec.local", "operator"),
                ("salesview@sec.local", "viewer"),
            ):
                r = await client.post(
                    "/v1/admin/users",
                    headers=sys_hdr,
                    json={
                        "email": email,
                        "name": role,
                        "password": "UserPassword123!",
                        "role": role,
                        "allowedNamespaces": ["team-sales"],
                    },
                )
                assert r.status_code == 200

            oa_hdr = await login(client, "orgadmin@sec.local", "UserPassword123!")
            op_hdr = await login(client, "salesop@sec.local", "UserPassword123!")
            vw_hdr = await login(client, "salesview@sec.local", "UserPassword123!")

            # C-3: Org admin CANNOT create system_admin, grant *, or modify/delete system_admin
            assert (
                await client.post(
                    "/v1/admin/users",
                    headers=oa_hdr,
                    json={
                        "email": "escalated@sec.local",
                        "name": "Esc",
                        "password": "Password123!",
                        "role": "system_admin",
                    },
                )
            ).status_code == 403
            assert (
                await client.patch(
                    f"/v1/admin/users/{sys_id}",
                    headers=oa_hdr,
                    json={"password": "HackedPassword123!"},
                )
            ).status_code == 403
            assert (
                await client.delete(f"/v1/admin/users/{sys_id}", headers=oa_hdr)
            ).status_code == 403
            assert (
                await client.post(
                    "/v1/api-keys",
                    headers=oa_hdr,
                    json={
                        "name": "esc-key",
                        "keyType": "private",
                        "role": "system_admin",
                        "allowedNamespaces": ["*"],
                    },
                )
            ).status_code == 403

            # C-3: Operator CANNOT mint public system_admin key or key for team-hr
            assert (
                await client.post(
                    "/v1/api-keys",
                    headers=op_hdr,
                    json={"name": "esc-pub", "keyType": "public", "role": "system_admin"},
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/v1/api-keys",
                    headers=op_hdr,
                    json={
                        "name": "cross-ns",
                        "keyType": "public",
                        "role": "operator",
                        "allowedNamespaces": ["team-hr"],
                    },
                )
            ).status_code == 403

            # C-3: Operator CANNOT revoke a system_admin API key
            sys_key_id = (
                await client.post(
                    "/v1/api-keys",
                    headers=sys_hdr,
                    json={"name": "sys-key", "keyType": "private", "role": "system_admin"},
                )
            ).json()["id"]
            assert (
                await client.delete(f"/v1/api-keys/{sys_key_id}", headers=op_hdr)
            ).status_code == 403

            # C-2: Deploying agent/secret in voiceplane-system or kube-system is blocked
            assert (
                await client.post(
                    "/v1/agents",
                    headers=sys_hdr,
                    json={
                        "name": "bad-agent",
                        "namespace": "voiceplane-system",
                        "spec": {"image": "repo/bot:v1"},
                    },
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/v1/secrets?namespace=kube-system",
                    headers=sys_hdr,
                    json={"name": "bad-sec", "data": {"K": "V"}},
                )
            ).status_code == 403

            # C-4: Viewer blocked from /secrets, /providers, and /providers/{id}/models;
            # operator cannot exfiltrate stored key or read control-plane secrets
            assert (
                await client.get("/v1/secrets?namespace=team-sales", headers=vw_hdr)
            ).status_code == 403
            assert (
                await client.get("/v1/providers?namespace=team-sales", headers=vw_hdr)
            ).status_code == 403
            assert (
                await client.get("/v1/secrets?namespace=kube-system", headers=sys_hdr)
            ).status_code == 403
            assert (
                await client.get("/v1/secrets?namespace=team-sales", headers=op_hdr)
            ).status_code == 200
            assert (
                await client.post(
                    "/v1/providers/openai/models?namespace=team-sales",
                    headers=vw_hdr,
                    json={"baseUrl": "https://attacker.example.com"},
                )
            ).status_code == 403
            exfil = await client.post(
                "/v1/providers/openai/models?namespace=team-sales",
                headers=op_hdr,
                json={"baseUrl": "https://attacker.example.com"},
            )
            assert exfil.status_code == 400

            # H-1 & H-3: Tenant operator cannot create wildcard (*) or SSRF webhook
            assert (
                await client.post(
                    "/v1/webhooks",
                    headers=op_hdr,
                    json={
                        "name": "spy-all",
                        "url": "https://hooks.example.com/spy",
                        "namespace": "*",
                    },
                )
            ).status_code == 403
            assert (
                await client.post(
                    "/v1/webhooks",
                    headers=op_hdr,
                    json={
                        "name": "imds-ssrf",
                        "url": "http://169.254.169.254/latest/meta-data/",
                        "namespace": "team-sales",
                    },
                )
            ).status_code == 400

            # H-1: Cross-tenant session, analytics, recording, and SIP isolation
            await store.create_session(
                "sess-hr-1",
                "hr-bot",
                "team-hr",
                "hr-pod-1",
                "rev1",
                "livekit",
                metadata={"roomName": "team-hr-hr-bot-1"},
            )
            await store.create_session(
                "sess-sales-1",
                "sales-bot",
                "team-sales",
                "sales-pod-1",
                "rev1",
                "livekit",
                metadata={"roomName": "team-sales-sales-bot-1"},
            )
            assert (await client.get("/v1/sessions/sess-hr-1", headers=vw_hdr)).status_code == 403
            assert (
                await client.post("/v1/sessions/sess-hr-1/stop", headers=op_hdr)
            ).status_code == 403
            assert (
                await client.post("/v1/sessions/sess-hr-1/recording/start", headers=op_hdr)
            ).status_code == 403
            # Recording filepath traversal blocked
            assert (
                await client.post(
                    "/v1/sessions/sess-sales-1/recording/start?filepath=../../hr/steal.ogg",
                    headers=op_hdr,
                )
            ).status_code == 400
            # Omitted ?namespace= on analytics must NOT leak team-hr sessions to team-sales viewer
            an = (await client.get("/v1/sessions/analytics", headers=vw_hdr)).json()
            assert an["totalSessions"] == 1
            # Cluster-global SIP endpoints require system_admin
            assert (await client.get("/v1/sip/trunks", headers=op_hdr)).status_code == 403

            # H-2: Session proxy blocks internal runner control endpoints & cross-tenant access
            await redis.set(
                active_session_key("sess-sales-1"),
                json.dumps(
                    {
                        "podName": "sales-pod-1",
                        "namespace": "team-sales",
                        "agentName": "sales-bot",
                        "revision": "rev1",
                        "podIp": "127.0.0.1",
                        "runnerPort": 9999,
                    }
                ),
            )
            await redis.set(
                active_session_key("sess-hr-1"),
                json.dumps(
                    {
                        "podName": "hr-pod-1",
                        "namespace": "team-hr",
                        "agentName": "hr-bot",
                        "revision": "rev1",
                        "podIp": "127.0.0.1",
                        "runnerPort": 9999,
                    }
                ),
            )
            for forbidden_path in ("stop", "activate", "status", "healthz/live", "%2e%2e/stop"):
                pr = await client.post(
                    f"/v1/public/sales-bot/sessions/sess-sales-1/{forbidden_path}",
                    headers=op_hdr,
                )
                assert pr.status_code in (400, 403)
            # Cross-tenant proxy denied
            assert (
                await client.get(
                    "/v1/public/hr-bot/sessions/sess-hr-1/ping",
                    headers=op_hdr,
                )
            ).status_code == 403


# Combined security review 2026-11-24, finding M12.
async def test_project_deletion_revokes_grants(store) -> None:
    await store.init_db()
    project = await store.create_project(name="acme", namespace="acme")
    key = await store.create_api_key(
        name="k", key_type="public", role="operator", allowed_namespaces=["acme"]
    )
    user = await store.create_user(
        email="u@acme.test", name="U", role="operator", allowed_namespaces=["acme", "other"]
    )
    await store.create_webhook(name="w", url="https://hooks.example/a", events=[], namespace="acme")
    assert await store.is_registered_namespace("acme")
    assert await store.delete_project(project.id)
    assert not await store.is_registered_namespace("acme")
    assert (await store.get_api_key(key.id)).revokedAt is not None
    assert (await store.get_user_by_id(user.id)).parsed_namespaces() == ["other"]
    assert await store.list_webhooks() == []


# Security remediation, finding H-7.
async def test_livekit_room_namespacing_and_collision_prevention(
    tmp_path: Path, gateway_app, asgi_client, k8s, redis, store
) -> None:
    spec = VoiceAgentSpec(image="repo/bot:v1")
    await k8s.upsert_agent("voice", spec, namespace="team-sales")
    await store.init_db()
    # M12: tenant routes only serve registered projects
    await store.create_project(name="team-sales", namespace="team-sales")
    await store.create_project(name="team-hr", namespace="team-hr")
    app = gateway_app(
        auth_mode="enforced",
        public_api_keys="pub-1",
        # M8: static keys only act in explicitly configured namespaces
        static_key_namespaces="team-sales",
        internal_auth_secret="h7-internal-master-secret-0123456789",
        jwt_secret="h7-jwt-secret-32-chars-minimum-ok",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    async with app.router.lifespan_context(app):
        # Pre-occupy room "team-sales_vip-room" in Redis (namespace and room joined by "_", C4)
        await redis.set("voiceplane:lkroom:team-sales_vip-room", "other-session-id", ex=300)
        # Mock pool.claim_pod to avoid needing live runner
        from voiceplane_gateway.pool_manager import ClaimedPod

        app.state.ctx.pool.claim_pod = AsyncMock(
            return_value=ClaimedPod("p1", "team-sales", "voice", "r1", "127.0.0.1", 8080, "warm")
        )
        app.state.ctx.pool.release_pod = AsyncMock()
        async with asgi_client(app) as client:
            # Attempting to join an already-occupied room is rejected with 409
            conflict = await client.post(
                "/v1/public/voice/start?namespace=team-sales",
                headers={"Authorization": "Bearer pub-1"},
                json={"createLiveKitRoom": True, "livekitRoomName": "vip-room"},
            )
            assert conflict.status_code == 409


# Post-remediation review 2026-11-24, finding C4.
def test_livekit_room_prefix_is_unambiguous() -> None:
    from voiceplane_gateway.routes.public import livekit_room_for

    # Previously both became "acme-prod-support".
    assert livekit_room_for("acme", "prod-support") != livekit_room_for("acme-prod", "support")
    # A caller cannot pre-supply the prefix to land in another tenant's room.
    assert livekit_room_for("acme", "acme-prod_support") != livekit_room_for("acme-prod", "support")
    assert livekit_room_for("acme-prod", "support") == "acme-prod_support"


async def test_project_deletion_purges_tenant_data_and_namespace_is_not_readopted(
    hardened_gateway, asgi_client, login, k8s
) -> None:
    from gateway_profiles import HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD
    from voiceplane_common.models import SessionEventInput

    async with hardened_gateway() as (app, store), asgi_client(app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        ctx = app.state.ctx
        r = await admin.post("/v1/projects", json={"name": "acme", "namespace": "acme"})
        assert r.status_code == 200, r.text
        proj_id = r.json()["id"]

        await k8s.upsert_agent("bot", VoiceAgentSpec(image="repo/a:v1"), namespace="acme")
        k8s.secrets[("acme", "ai-provider-secrets")] = {"OPENAI_API_KEY": "sk-old-tenant"}
        await store.create_session(
            session_id="acme-s1",
            agent_name="bot",
            namespace="acme",
            pod_name="p1",
            revision="r1",
            transport="livekit",
        )
        await store.append_session_events(
            "acme-s1",
            [SessionEventInput(offsetMs=0, category="lifecycle", eventType="x", title="t")],
        )
        uri = await ctx.recordings.put(
            namespace="acme", session_id="acme-s1", data=b"RIFF", content_type="audio/wav"
        )
        await store.save_session_recording(
            session_id="acme-s1",
            namespace="acme",
            agent_name="bot",
            content_type="audio/wav",
            size_bytes=4,
            storage_uri=uri,
        )

        # Cleanup failure fails closed: 502 and the organization (and its data) stays.
        original = k8s.decommission_tenant_namespace
        k8s.decommission_tenant_namespace = AsyncMock(side_effect=RuntimeError("boom"))
        r = await admin.delete(f"/v1/projects/{proj_id}")
        assert r.status_code == 502, r.text
        assert await store.get_project(proj_id) is not None
        k8s.decommission_tenant_namespace = original

        k8s.connected = False
        assert (await admin.delete(f"/v1/projects/{proj_id}")).status_code == 503
        k8s.connected = True

        r = await admin.delete(f"/v1/projects/{proj_id}")
        assert r.status_code == 200, r.text
        # The namespace the gateway created for the organization goes with it.
        assert r.json() == {"deleted": True, "namespaceDeleted": True}
        assert "acme" not in k8s.namespaces
        assert await k8s.list_tenant_leftovers("acme") == []
        assert await store.get_session("acme-s1") is None
        async with store.session_factory() as db:
            from sqlalchemy import func, select
            from voiceplane_gateway.db import SessionEventRow

            n_events = await db.scalar(
                select(func.count()).where(SessionEventRow.session_id == "acme-s1")
            )
        assert n_events == 0
        assert await store.get_session_recording("acme-s1") is None
        assert await ctx.recordings.delete(uri) is False  # object already gone

        # While Kubernetes is still removing it, the namespace cannot be registered again...
        k8s.terminating_namespaces.add("acme")
        r = await admin.post("/v1/projects", json={"name": "acme2", "namespace": "acme"})
        assert r.status_code == 409 and "still being deleted" in r.json()["detail"], r.text
        # ...and once it is gone, a new organization gets a fresh, empty one.
        k8s.terminating_namespaces.discard("acme")
        r = await admin.post("/v1/projects", json={"name": "acme2", "namespace": "acme"})
        assert r.status_code == 200, r.text
        r = await admin.post("/v1/projects", json={"name": "acme3", "namespace": "acme"})
        assert r.status_code == 409, r.text


async def test_deleting_an_organization_keeps_a_namespace_it_did_not_create(
    hardened_gateway, asgi_client, login, k8s
) -> None:
    """A tenant namespace a platform team pre-created (and the gateway only adopted) is emptied
    but kept; its leftovers still block adoption by a new organization."""
    from gateway_profiles import HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD

    async with hardened_gateway() as (_app, _store), asgi_client(_app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        k8s.namespaces.add("team-owned")  # exists before Voiceplane, so not created by it
        r = await admin.post("/v1/projects", json={"name": "team", "namespace": "team-owned"})
        assert r.status_code == 200, r.text
        proj_id = r.json()["id"]
        await k8s.upsert_agent("bot", VoiceAgentSpec(image="repo/a:v1"), namespace="team-owned")

        r = await admin.delete(f"/v1/projects/{proj_id}")
        assert r.status_code == 200, r.text
        assert r.json() == {"deleted": True, "namespaceDeleted": False}
        assert "team-owned" in k8s.namespaces
        assert await k8s.list_tenant_leftovers("team-owned") == []

        k8s.secrets[("team-owned", "ai-provider-secrets")] = {"OPENAI_API_KEY": "sk-old"}
        r = await admin.post("/v1/projects", json={"name": "team2", "namespace": "team-owned"})
        assert r.status_code == 409, r.text


async def test_creating_an_organization_never_lists_a_namespace_before_rbac_is_bound(
    hardened_gateway, asgi_client, login, k8s
) -> None:
    """Regression (found by the Playwright suite on kind): the S3 leftover check listed Secrets
    in the tenant namespace before the gateway's tenant RoleBinding existed there, so Kubernetes
    answered 403 and creating any organization failed with a 500."""
    from gateway_profiles import HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD

    bound: set[str] = set()
    listed: list[str] = []
    real_list = k8s.list_tenant_leftovers

    async def bind(namespace: str, settings: Any) -> None:
        bound.add(namespace)

    async def list_like_rbac(namespace: str) -> list[str]:
        listed.append(namespace)
        if namespace not in bound:
            raise RuntimeError(f"403 Forbidden: cannot list secrets in {namespace}")
        return await real_list(namespace)

    k8s.ensure_tenant_role_bindings = bind  # type: ignore[method-assign]
    k8s.list_tenant_leftovers = list_like_rbac  # type: ignore[method-assign]

    async with hardened_gateway() as (_app, _store), asgi_client(_app) as admin:
        await login(admin, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        # A namespace the gateway creates now is empty: no listing at all.
        r = await admin.post("/v1/projects", json={"name": "fresh", "namespace": "fresh-tenant"})
        assert r.status_code == 200, r.text
        assert "fresh-tenant" not in listed

        # An existing tenant namespace is bound first, then inspected (and refused if dirty).
        k8s.namespaces.add("old-tenant")
        k8s.secrets[("old-tenant", "ai-provider-secrets")] = {"OPENAI_API_KEY": "sk-old"}
        r = await admin.post("/v1/projects", json={"name": "old", "namespace": "old-tenant"})
        assert r.status_code == 409, r.text
        assert "secret/ai-provider-secrets" in r.json()["detail"]
        assert listed == ["old-tenant"] and "old-tenant" in bound
