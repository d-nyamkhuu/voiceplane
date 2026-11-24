"""Tier 1 verification tests: audit logs, CSV/JSON export, internal HMAC auth, and rate limits."""

from __future__ import annotations

import json

import fakeredis.aioredis
import httpx
import pytest
from pipecat_k8s_common.auth import sign_internal_request, verify_internal_request
from pipecat_k8s_common.crd import PipecatAgentSpec
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_operator.pod_builder import build_agent_pod_manifest


class _StubK8s(K8sControlPlane):
    def __init__(self) -> None:
        super().__init__(default_namespace="pipecat-agents")
        self.connected = True

    async def list_agents(self, namespace: str | None = None):
        return []

    async def list_pods(self, agent_name: str | None = None, namespace: str | None = None):
        return []

    async def list_secrets(self, namespace: str | None = None):
        return []


def _verify(secret: str, body: bytes, hdrs: dict[str, str]) -> bool:
    return verify_internal_request(
        secret,
        body,
        hdrs["X-Pipecat-Timestamp"],
        hdrs["X-Pipecat-Signature"],
        method="POST",
        path="/cb",
        nonce_header=hdrs["X-Pipecat-Nonce"],
        version_header=hdrs["X-Pipecat-Sig-Version"],
    )


def test_internal_hmac_signing_and_replay_window() -> None:
    body = b'{"podName":"p1","status":"completed"}'
    headers = sign_internal_request(
        "shared-secret", body, timestamp=1700000000, method="POST", path="/cb"
    )
    # Expired timestamp (>60s skew) rejected
    assert not _verify("shared-secret", body, headers)
    fresh = sign_internal_request("shared-secret", body, method="POST", path="/cb")
    assert _verify("shared-secret", body, fresh)
    assert not _verify("wrong-secret", body, fresh)


def test_pod_builder_injects_only_derived_pod_keys() -> None:
    manifest = build_agent_pod_manifest(
        agent_name="voice",
        namespace="pipecat-agents",
        revision="abc1234567",
        spec=PipecatAgentSpec(image="repo/bot:v1"),
        internal_auth_secret="hmac-top-secret",
    )
    env_map = {e["name"]: e.get("value") for e in manifest["spec"]["containers"][0]["env"]}
    assert "hmac-top-secret" not in env_map.values()
    assert env_map["PIPECAT_RUNNER_COMMAND_KEY"]
    assert env_map["PIPECAT_RUNNER_CALLBACK_KEY"]
    assert env_map["PIPECAT_RUNNER_COMMAND_KEY"] != env_map["PIPECAT_RUNNER_CALLBACK_KEY"]


@pytest.mark.asyncio
async def test_audit_logs_rate_limiting_and_internal_hmac(tmp_path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = _StubK8s()
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'tier1.db'}")
    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="tier1-jwt-secret-key-32-chars-min",
        internal_auth_secret="tier1-internal-hmac-secret",
        admin_email="admin@tier1.local",
        admin_password="password123",
        rate_limit_login_rpm=3,
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=k8s, session_store=store
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Login succeeds and writes audit event
            login = await client.post(
                "/auth/login",
                json={"email": "admin@tier1.local", "password": "password123"},
            )
            assert login.status_code == 200
            admin_hdr = {"Authorization": f"Bearer {login.cookies["__Host-pipecat_session"]}"}

            # 2. Failed logins trigger audit logs AND rate limiting (limit=3/min)
            assert (
                await client.post(
                    "/auth/login", json={"email": "admin@tier1.local", "password": "wrong"}
                )
            ).status_code == 401
            assert (
                await client.post(
                    "/auth/login", json={"email": "admin@tier1.local", "password": "wrong"}
                )
            ).status_code == 401
            # 4th login attempt within 1 minute hits Redis 429 rate limit!
            rl = await client.post(
                "/auth/login", json={"email": "admin@tier1.local", "password": "wrong"}
            )
            assert rl.status_code == 429
            assert "Retry-After" in rl.headers

            # 3. Verify Audit Logs recorded login + login_failed + API key + CSV/JSON export
            await client.post(
                "/v1/api-keys",
                headers=admin_hdr,
                json={"name": "audit-key", "keyType": "public", "role": "operator"},
            )
            logs_resp = await client.get("/v1/audit-logs", headers=admin_hdr)
            assert logs_resp.status_code == 200
            actions = [r["action"] for r in logs_resp.json()]
            assert "auth.login" in actions
            assert "auth.login_failed" in actions
            assert "api_key.create" in actions

            csv_resp = await client.get("/v1/audit-logs/export?format=csv", headers=admin_hdr)
            assert csv_resp.status_code == 200
            assert "actorEmail,actorRole" in csv_resp.text

            json_resp = await client.get("/v1/audit-logs/export?format=json", headers=admin_hdr)
            assert json_resp.status_code == 200
            assert len(json.loads(json_resp.text)) >= 3

            # 4. Internal callback requires valid HMAC signature
            payload_bytes = b'{"podName":"p1","status":"completed"}'
            unsigned = await client.post(
                "/internal/sessions/nonexistent/complete",
                content=payload_bytes,
                headers={"Content-Type": "application/json"},
            )
            assert unsigned.status_code == 401

            # Even a validly signed request for an unknown session gets the same 401
            signed_hdrs = {
                "Content-Type": "application/json",
                **sign_internal_request(
                    "tier1-internal-hmac-secret",
                    payload_bytes,
                    method="POST",
                    path="/internal/sessions/nonexistent/complete",
                ),
            }
            signed = await client.post(
                "/internal/sessions/nonexistent/complete",
                content=payload_bytes,
                headers=signed_hdrs,
            )
            assert signed.status_code == 401

    await redis.aclose()
    await store.close()
