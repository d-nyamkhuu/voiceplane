"""Security regression tests covering all Critical (C-1..C-6) and High (H-1..H-10) fixes."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from unittest.mock import AsyncMock

import fakeredis.aioredis
import httpx
import pytest
from fastapi import Request
from fastapi.testclient import TestClient
from pipecat_k8s_common.auth import (
    mint_callback_token,
    sign_internal_request,
    verify_internal_request,
)
from pipecat_k8s_common.crd import EnvVarSpec, PipecatAgentSpec, PoolCounts, compute_revision
from pipecat_k8s_common.models import AgentResponse, SecretSetSummary
from pipecat_k8s_common.state import active_session_key
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_gateway.rate_limit import client_ip
from pipecat_k8s_gateway.ssrf import SSRFBlockedError, validate_outbound_url
from pipecat_k8s_operator.main import reconcile_agent
from pipecat_k8s_operator.pod_builder import build_agent_pod_manifest
from starlette.websockets import WebSocketDisconnect


class _SecK8s(K8sControlPlane):
    def __init__(self) -> None:
        super().__init__(default_namespace="pipecat-agents")
        self.connected = True
        self.agents: dict[tuple[str, str], AgentResponse] = {}
        self.secrets: dict[tuple[str, str], dict[str, str]] = {}

    async def get_agent(self, name: str, namespace: str | None = None) -> AgentResponse | None:
        return self.agents.get((namespace or self.default_namespace, name))

    async def list_agents(self, namespace: str | None = None) -> list[AgentResponse]:
        ns = namespace or self.default_namespace
        if ns == "*":
            return list(self.agents.values())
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

    async def list_secrets(self, namespace: str | None = None) -> list[SecretSetSummary]:
        ns = namespace or self.default_namespace
        return [
            SecretSetSummary(name=name, namespace=s_ns, type="Opaque", keys=sorted(data.keys()))
            for (s_ns, name), data in self.secrets.items()
            if ns == "*" or s_ns == ns
        ]

    async def get_secret_value(
        self, key: str, namespace: str | None = None, secret_name: str | None = None
    ) -> str | None:
        ns = namespace or self.default_namespace
        if secret_name:
            return self.secrets.get((ns, secret_name), {}).get(key)
        for (s_ns, _), data in self.secrets.items():
            if s_ns == ns and key in data:
                return data[key]
        return None


# ---------- C-1: SPA Path Traversal ----------


@pytest.mark.asyncio
async def test_c1_spa_path_traversal_blocked(tmp_path: Path) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    (dist_dir / "app.js").write_text("console.log('ok')", encoding="utf-8")
    secret_file = tmp_path / "host-secret.txt"
    secret_file.write_text("SUPER_SECRET_TOKEN", encoding="utf-8")

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'c1.db'}")
    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="c1-jwt-secret-32-chars-minimum-ok",
        dashboard_dist_dir=str(dist_dir),
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=_SecK8s(), session_store=store
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            ok_asset = await client.get("/app.js")
            assert ok_asset.status_code == 200
            assert "console.log" in ok_asset.text

            # Traversal attempts must never leak files outside dist_dir
            for bad_path in (
                f"/{secret_file}",
                "/../host-secret.txt",
                "/%2e%2e/host-secret.txt",
                "//etc/passwd",
            ):
                resp = await client.get(bad_path)
                assert "SUPER_SECRET_TOKEN" not in resp.text
                assert "root:x:0:0:" not in resp.text
                assert resp.text == "<html>SPA</html>"
    await redis.aclose()
    await store.close()


# ---------- C-2: Operator Pod Security & Reserved System Namespaces ----------


@pytest.mark.asyncio
async def test_c2_pod_builder_and_reserved_namespaces() -> None:
    spec = PipecatAgentSpec(
        image="repo/bot:v1",
        serviceAccountName="pipecat-controller",
        env=[
            EnvVarSpec(name="PIPECAT_INTERNAL_AUTH_SECRET", value="overridden"),
            EnvVarSpec(name="POD_NAMESPACE", value="kube-system"),
            EnvVarSpec(name="MY_APP_VAR", value="safe"),
        ],
    )
    manifest = build_agent_pod_manifest(
        agent_name="voice",
        namespace="pipecat-agents",
        revision="rev1234567",
        spec=spec,
        internal_auth_secret="real-secret",
    )
    pod_spec = manifest["spec"]
    assert pod_spec["automountServiceAccountToken"] is False
    assert "serviceAccountName" not in pod_spec
    assert pod_spec["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    env_map = {e["name"]: e.get("value") for e in pod_spec["containers"][0]["env"]}
    assert env_map["PIPECAT_INTERNAL_AUTH_SECRET"] == "real-secret"
    assert env_map["PIPECAT_REQUIRE_INTERNAL_AUTH"] == "true"
    assert env_map["MY_APP_VAR"] == "safe"

    with pytest.raises(ValueError, match="forbidden"):
        build_agent_pod_manifest(
            agent_name="voice",
            namespace="pipecat-agents",
            revision="rev1234567",
            spec=spec,
            allow_custom_service_account=True,
        )

    # Operator refuses reconciling PipecatAgent in reserved control-plane namespaces
    res = await reconcile_agent(
        name="evil", namespace="pipecat-system", spec_dict={"image": "repo/evil:v1"}
    )
    assert res is not None and res["phase"] == "Rejected"


# ---------- C-3, C-4, H-1, H-2, H-3, H-6, H-7, H-9, H-10 ----------


@pytest.mark.asyncio
async def test_rbac_escalation_ssrf_tenancy_proxy_and_cors(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = _SecK8s()
    k8s.secrets[("team-sales", "ai-provider-secrets")] = {
        "OPENAI_API_KEY": "sk-super-secret-do-not-exfiltrate"
    }
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'sec_all.db'}")
    settings = GatewaySettings(
        jwt_secret="sec-all-jwt-secret-32-chars-minimum",
        internal_auth_secret="sec-internal-hmac-secret",
        gateway_public_url="https://console.example.com",
        admin_email="sysadmin@sec.local",
        admin_password="SysAdminPassword123!",
        rate_limit_login_rpm=20,
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    # H-9: default auth_mode must be "enforced"
    assert settings.auth_mode == "enforced"

    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=k8s, session_store=store
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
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
            sys_hdr = {"Authorization": f"Bearer {sys_login.json()['accessToken']}"}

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

            oa_tok = (
                await client.post(
                    "/auth/login",
                    json={"email": "orgadmin@sec.local", "password": "UserPassword123!"},
                )
            ).json()["accessToken"]
            op_tok = (
                await client.post(
                    "/auth/login",
                    json={"email": "salesop@sec.local", "password": "UserPassword123!"},
                )
            ).json()["accessToken"]
            vw_tok = (
                await client.post(
                    "/auth/login",
                    json={"email": "salesview@sec.local", "password": "UserPassword123!"},
                )
            ).json()["accessToken"]
            oa_hdr = {"Authorization": f"Bearer {oa_tok}"}
            op_hdr = {"Authorization": f"Bearer {op_tok}"}
            vw_hdr = {"Authorization": f"Bearer {vw_tok}"}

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

            # C-2: Deploying agent/secret in pipecat-system or kube-system is blocked
            assert (
                await client.post(
                    "/v1/agents",
                    headers=sys_hdr,
                    json={
                        "name": "bad-agent",
                        "namespace": "pipecat-system",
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
                await client.get("/v1/organizations/team-sales/secrets", headers=vw_hdr)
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

    await redis.aclose()
    await store.close()


# ---------- H-4: Internal Callback Fail-Closed, Per-Session Token & Nonce Replay ----------


@pytest.mark.asyncio
async def test_h4_internal_callback_fail_closed_and_nonce_replay(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'h4.db'}")
    # Even when internal_auth_secret is empty, unauthenticated callbacks must fail closed!
    settings = GatewaySettings(
        auth_mode="enforced",
        internal_auth_secret="",
        session_token_secret="session-secret-32-chars-minimum-ok",
        jwt_secret="h4-jwt-secret-32-chars-minimum-ok",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=_SecK8s(), session_store=store
    )
    async with app.router.lifespan_context(app):
        await store.create_session("s-cb-1", "bot", "pipecat-agents", "pod-real", "r1", "livekit")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            unauth = await client.post(
                "/internal/sessions/s-cb-1/complete",
                json={"podName": "pod-real", "status": "completed"},
            )
            assert unauth.status_code == 401

            # Forged token for wrong pod rejected
            bad_tok = mint_callback_token(settings.session_token_secret, "s-cb-1", "pod-other")
            assert (
                await client.post(
                    "/internal/sessions/s-cb-1/complete",
                    headers={"X-Pipecat-Callback-Token": bad_tok},
                    json={"podName": "pod-other", "status": "completed"},
                )
            ).status_code == 401

            # Valid session+pod callback token succeeds
            good_tok = mint_callback_token(settings.session_token_secret, "s-cb-1", "pod-real")
            ok_resp = await client.post(
                "/internal/sessions/s-cb-1/complete",
                headers={"X-Pipecat-Callback-Token": good_tok},
                json={"podName": "pod-spoofed-ignored", "status": "completed"},
            )
            assert ok_resp.status_code == 200 and ok_resp.json()["recorded"] is True

    # v2 HMAC binds method + path + nonce
    hdrs = sign_internal_request("my-secret", b"{}", method="POST", path="/activate")
    assert verify_internal_request(
        "my-secret",
        b"{}",
        hdrs["X-Pipecat-Timestamp"],
        hdrs["X-Pipecat-Signature"],
        method="POST",
        path="/activate",
        nonce_header=hdrs["X-Pipecat-Nonce"],
        version_header=hdrs["X-Pipecat-Sig-Version"],
    )
    assert not verify_internal_request(
        "my-secret",
        b"{}",
        hdrs["X-Pipecat-Timestamp"],
        hdrs["X-Pipecat-Signature"],
        method="POST",
        path="/stop",  # wrong path rejected!
        nonce_header=hdrs["X-Pipecat-Nonce"],
        version_header=hdrs["X-Pipecat-Sig-Version"],
    )
    assert not verify_internal_request("", b"{}", "1", "sig")  # fail-closed on empty secret

    await redis.aclose()
    await store.close()


# ---------- C-5: Unauthenticated Telephony WebSocket Rejected ----------


def test_c5_unauthenticated_telephony_ws_rejected(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'c5.db'}")
    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="c5-jwt-secret-32-chars-minimum-ok",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=_SecK8s(), session_store=store
    )
    with (
        TestClient(app) as client,
        pytest.raises(WebSocketDisconnect) as exc_info,
        client.websocket_connect("/ws/twilio?agent=voice-bot"),
    ):
        pass
    assert exc_info.value.code == 1008


# ---------- H-5: OAuth2 CSRF Cookie Binding, Email Verification & Group Revocation ----------


@pytest.mark.asyncio
async def test_h5_oauth2_csrf_and_privilege_revocation(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'h5.db'}")
    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="h5-jwt-secret-32-chars-minimum-ok",
        oauth2_enabled=True,
        oauth2_authorize_url="https://idp.example.com/authorize",
        oauth2_token_url="https://idp.example.com/token",
        oauth2_userinfo_url="https://idp.example.com/userinfo",
        oauth2_client_id="cid",
        oauth2_client_secret="csec",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=_SecK8s(), session_store=store
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Login sets HttpOnly OAuth state cookie
            redir = await client.get("/auth/oauth2/login", follow_redirects=False)
            assert redir.status_code == 302
            assert "pipecat_oauth_state" in redir.cookies

            # Callback without matching cookie rejected (Login CSRF protection)
            client.cookies.clear()
            cb_csrf = await client.get(
                "/auth/oauth2/callback?code=abc&state=forged",
                follow_redirects=False,
            )
            assert cb_csrf.status_code == 400

        # Refuse OAuth2 auto-linking over an existing local admin account
        with pytest.raises(ValueError, match="local account already exists"):
            await store.upsert_oauth_user(
                email=settings.admin_email,
                name="Attacker",
                subject="evil-sub",
            )

        # Group removal revokes role and namespaces when sync_role/sync_namespaces=True
        u1 = await store.upsert_oauth_user(
            email="dev@example.com",
            name="Dev",
            subject="sub-1",
            default_role="viewer",
            synced_role="admin",
            allowed_namespaces=["team-sales"],
            sync_role=True,
            sync_namespaces=True,
        )
        assert u1.role == "admin" and u1.allowedNamespaces == ["team-sales"]

        u2 = await store.upsert_oauth_user(
            email="dev@example.com",
            name="Dev",
            subject="sub-1",
            default_role="viewer",
            synced_role=None,
            allowed_namespaces=None,
            default_namespace="pipecat-agents",
            sync_role=True,
            sync_namespaces=True,
        )
        assert u2.role == "viewer" and u2.allowedNamespaces == ["pipecat-agents"]

    await redis.aclose()
    await store.close()


# ---------- H-3, H-7, H-10, C-6, H-8 Unit & Helm Guards ----------


@pytest.mark.asyncio
async def test_ssrf_validator_and_trusted_proxy_client_ip() -> None:
    for bad in (
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8000/metrics",
        "http://10.0.0.5:6379/",
        "http://[::ffff:169.254.169.254]/",
        "http://metadata.google.internal/",
        "http://pipecat-redis.pipecat-system.svc.cluster.local:6379",
        "file:///etc/passwd",
        "https://user:pass@example.com/",
    ):
        with pytest.raises(SSRFBlockedError):
            await validate_outbound_url(bad, resolve_dns=False)

    # Explicit internal allowlist permits on-prem model servers
    ok = await validate_outbound_url(
        "http://vllm.ai-models.svc.cluster.local:8000/v1",
        allow_internal_hosts=["*.ai-models.svc.cluster.local"],
        resolve_dns=False,
    )
    assert ok.startswith("http://vllm.")

    # H-10: X-Forwarded-For / Forwarded / X-Real-IP ignored unless peer is in trusted_proxies
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/auth/login",
        "headers": [(b"x-forwarded-for", b"1.2.3.4")],
        "client": ("198.51.100.20", 12345),
    }
    req = Request(scope)
    assert client_ip(req, trusted_proxies=[]) == "198.51.100.20"
    assert client_ip(req, trusted_proxies=["198.51.100.0/24"]) == "1.2.3.4"

    # Multi-hop XFF picks rightmost untrusted external IP (ignores spoofed leftmost IP)
    req_multi = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/login",
            "headers": [(b"x-forwarded-for", b"9.9.9.9, 203.0.113.45, 10.244.0.10")],
            "client": ("10.244.0.244", 44321),
        }
    )
    assert client_ip(req_multi, trusted_proxies=["10.0.0.0/8"]) == "203.0.113.45"

    # RFC 7239 Forwarded header (IPv6 with port + proto) when XFF absent
    req_fwd = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/login",
            "headers": [
                (b"forwarded", b'for="[2001:db8:cafe::17]:4711";proto=https, for=10.1.0.2')
            ],
            "client": ("10.244.0.244", 44321),
        }
    )
    assert client_ip(req_fwd, trusted_proxies=["10.0.0.0/8"]) == "2001:db8:cafe::17"
    assert client_ip(req_fwd, trusted_proxies=[]) == "10.244.0.244"

    # X-Real-IP fallback when neither XFF nor Forwarded is present
    req_real = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/auth/login",
            "headers": [(b"x-real-ip", b"198.51.100.77")],
            "client": ("10.244.0.244", 44321),
        }
    )
    assert client_ip(req_real, trusted_proxies=["10.0.0.0/8"]) == "198.51.100.77"
    assert client_ip(req_real, trusted_proxies=[]) == "10.244.0.244"


@pytest.mark.asyncio
async def test_h7_livekit_room_namespacing_and_collision_prevention(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = _SecK8s()
    spec = PipecatAgentSpec(image="repo/bot:v1")
    await k8s.upsert_agent("voice", spec, namespace="team-sales")
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'h7.db'}")
    settings = GatewaySettings(
        auth_mode="enforced",
        public_api_keys="pub-1",
        jwt_secret="h7-jwt-secret-32-chars-minimum-ok",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=k8s, session_store=store
    )
    async with app.router.lifespan_context(app):
        # Pre-occupy room "team-sales-vip-room" in Redis
        await redis.set("pipecat:lkroom:team-sales-vip-room", "other-session-id", ex=300)
        # Mock pool.claim_pod to avoid needing live runner
        from pipecat_k8s_gateway.pool_manager import ClaimedPod

        app.state.ctx.pool.claim_pod = AsyncMock(
            return_value=ClaimedPod("p1", "team-sales", "voice", "r1", "127.0.0.1", 8080, "warm")
        )
        app.state.ctx.pool.release_pod = AsyncMock()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Attempting to join an already-occupied room is rejected with 409
            conflict = await client.post(
                "/v1/public/voice/start?namespace=team-sales",
                headers={"Authorization": "Bearer pub-1"},
                json={"createLiveKitRoom": True, "livekitRoomName": "vip-room"},
            )
            assert conflict.status_code == 409

    await redis.aclose()
    await store.close()


def test_helm_security_templates_and_production_guard() -> None:
    # 1. productionGuard=true fails if placeholder dev secrets remain
    fail_res = subprocess.run(
        [
            "helm",
            "template",
            "prod",
            "charts/pipecat-kubernetes",
            "--set",
            "global.productionGuard=true",
        ],
        capture_output=True,
        text=True,
    )
    assert fail_res.returncode != 0
    assert "productionGuard" in fail_res.stderr

    # 2. Verify split RBAC, Redis auth+NetPol, Egress NetPol, Secret configs, Coturn deny rules
    ok_res = subprocess.run(
        [
            "helm",
            "template",
            "sec",
            "charts/pipecat-kubernetes",
            "--set",
            "coturn.enabled=true",
            "--set",
            "livekitSip.enabled=true",
            "--set",
            "livekitEgress.enabled=true",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    rendered = ok_res.stdout
    assert "sec-gateway" in rendered and "sec-operator" in rendered
    assert "--requirepass" in rendered
    assert "sec-redis-isolation" in rendered
    assert "169.254.0.0/16" in rendered
    assert "denied-peer-ip=169.254.0.0-169.254.255.255" in rendered
    assert "no-loopback-peers" in rendered
    # LiveKit / SIP / Egress / Coturn configs must be Secrets, not ConfigMaps
    assert "kind: ConfigMap\nmetadata:\n  name: sec-livekit-config" not in rendered
    assert "kind: Secret\nmetadata:\n  name: sec-livekit-config" in rendered
    assert "kind: Secret\nmetadata:\n  name: sec-coturn-config" in rendered
