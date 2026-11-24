"""Tests for dynamic provider discovery, on-prem URLs, webhook isolation, password, and SIP."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import fakeredis.aioredis
import httpx
import jwt
import pytest
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_gateway.routes.providers import discover_upstream_models
from pipecat_k8s_gateway.transports.livekit import LiveKitProvisioner, mint_livekit_sip_token


@pytest.mark.asyncio
async def test_dynamic_model_discovery_openai_ollama_gemini_anthropic() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "http://vllm.local:8000/v1/models":
            return httpx.Response(
                200, json={"data": [{"id": "meta-llama/Llama-3.3-70B-Instruct"}]}
            )
        if url == "http://ollama.local:11434/v1/models":
            return httpx.Response(404)
        if url == "http://ollama.local:11434/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:14b"}]})
        if "/v1beta/models" in url:
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "models/gemini-2.5-flash",
                            "displayName": "Gemini 2.5 Flash",
                            "supportedGenerationMethods": ["generateContent"],
                        }
                    ]
                },
            )
        if url == "https://api.anthropic.com/v1/models":
            return httpx.Response(
                200,
                json={"data": [{"id": "claude-sonnet-4-5", "display_name": "Claude Sonnet 4.5"}]},
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)

    vllm = await discover_upstream_models(
        "custom-llm", "http://vllm.local:8000/v1", api_key=None, transport=transport
    )
    assert vllm.ok is True
    assert [m.id for m in vllm.models] == ["meta-llama/Llama-3.3-70B-Instruct"]

    ollama = await discover_upstream_models(
        "custom-llm", "http://ollama.local:11434/v1", api_key=None, transport=transport
    )
    assert ollama.ok is True
    assert [m.id for m in ollama.models] == ["qwen2.5:14b"]

    gem = await discover_upstream_models(
        "gemini",
        "https://generativelanguage.googleapis.com",
        api_key="AIza-test",
        transport=transport,
    )
    assert gem.ok is True
    assert [m.id for m in gem.models] == ["gemini-2.5-flash"]

    anth = await discover_upstream_models(
        "anthropic",
        "https://api.anthropic.com",
        api_key="sk-ant-test",
        transport=transport,
    )
    assert anth.ok is True
    assert [m.id for m in anth.models] == ["claude-sonnet-4-5"]


def test_livekit_sip_token_claims() -> None:
    tok = mint_livekit_sip_token("devkey", "secret-dev-livekit-key-at-least-32-chars")
    claims = jwt.decode(tok, "secret-dev-livekit-key-at-least-32-chars", algorithms=["HS256"])
    assert claims["sip"]["admin"] is True
    assert claims["sip"]["call"] is True


@pytest.mark.asyncio
async def test_webhook_tenant_scoping_password_rotation_and_sip_api(tmp_path: Path) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'sec.db'}")
    await store.init_db()
    # M12: tenant routes only serve registered projects
    await store.create_project(name="team-sales", namespace="team-sales")
    await store.create_project(name="team-hr", namespace="team-hr")
    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="test-jwt-secret-key-32-chars-minimum",
        admin_email="admin@sec.local",
        admin_password="OldPassword123!",
        livekit_enabled=True,
        livekit_url="ws://localhost:7880",
        livekit_internal_url="ws://livekit.local:7880",
        livekit_api_key="devkey",
        livekit_api_secret="secret-dev-livekit-key-at-least-32-chars",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings,
        redis_client=redis,
        k8s_client=K8sControlPlane(default_namespace="pipecat-agents"),
        session_store=store,
    )

    async with app.router.lifespan_context(app):
        lk = LiveKitProvisioner(
            settings.livekit_url,
            settings.livekit_internal_url,
            settings.livekit_api_key,
            settings.livekit_api_secret,
        )
        lk.list_sip_inbound_trunks = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"sip_trunk_id": "ST_1", "name": "t1"}]
        )
        lk.create_sip_inbound_trunk = AsyncMock(  # type: ignore[method-assign]
            return_value={"sip_trunk_id": "ST_2", "name": "t2"}
        )
        lk.list_sip_dispatch_rules = AsyncMock(  # type: ignore[method-assign]
            return_value=[{"sip_dispatch_rule_id": "SDR_1"}]
        )
        lk.create_sip_dispatch_rule = AsyncMock(  # type: ignore[method-assign]
            return_value={"sip_dispatch_rule_id": "SDR_2"}
        )
        app.state.ctx.livekit = lk

        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            login = await client.post(
                "/auth/login",
                json={"email": "admin@sec.local", "password": "OldPassword123!"},
            )
            admin_hdr = {"Authorization": f"Bearer {login.cookies["__Host-pipecat_session"]}"}

            # 1. Self-service password rotation
            bad_pw = await client.post(
                "/auth/change-password",
                headers=admin_hdr,
                json={"currentPassword": "wrong", "newPassword": "NewPassword456!"},
            )
            assert bad_pw.status_code == 401

            ok_pw = await client.post(
                "/auth/change-password",
                headers=admin_hdr,
                json={"currentPassword": "OldPassword123!", "newPassword": "NewPassword456!"},
            )
            assert ok_pw.status_code == 200
            relogin = await client.post(
                "/auth/login",
                json={"email": "admin@sec.local", "password": "NewPassword456!"},
            )
            assert relogin.status_code == 200
            # L1: changing the password revokes every JWT minted before it
            stale = await client.get("/auth/me", headers=admin_hdr)
            assert stale.status_code == 401
            admin_hdr = {
                "Authorization": f"Bearer {relogin.cookies['__Host-pipecat_session']}"
            }

            # 2. Cross-tenant webhook scoping
            wh_hr = await client.post(
                "/v1/webhooks",
                headers=admin_hdr,
                json={
                    "name": "hr-hook",
                    "url": "https://hr.example.com/wh",
                    "namespace": "team-hr",
                },
            )
            wh_hr_id = wh_hr.json()["id"]
            await client.post(
                "/v1/webhooks",
                headers=admin_hdr,
                json={
                    "name": "sales-hook",
                    "url": "https://sales.example.com/wh",
                    "namespace": "team-sales",
                },
            )

            await client.post(
                "/v1/admin/users",
                headers=admin_hdr,
                json={
                    "email": "sales@sec.local",
                    "name": "Sales",
                    "password": "SalesPassword123!",
                    "role": "operator",
                    "allowedNamespaces": ["team-sales"],
                },
            )
            s_login = await client.post(
                "/auth/login",
                json={"email": "sales@sec.local", "password": "SalesPassword123!"},
            )
            sales_hdr = {"Authorization": f"Bearer {s_login.cookies["__Host-pipecat_session"]}"}

            visible_hooks = (await client.get("/v1/webhooks", headers=sales_hdr)).json()
            assert [h["name"] for h in visible_hooks] == ["sales-hook"]
            assert (
                await client.get(f"/v1/webhooks/{wh_hr_id}/deliveries", headers=sales_hdr)
            ).status_code == 403
            assert (
                await client.delete(f"/v1/webhooks/{wh_hr_id}", headers=sales_hdr)
            ).status_code == 403

            # 3. SIP Trunk & Dispatch Rule CRUD
            assert len((await client.get("/v1/sip/trunks", headers=admin_hdr)).json()) == 1
            created_trunk = await client.post(
                "/v1/sip/trunks",
                headers=admin_hdr,
                json={"name": "t2", "numbers": ["+15551234567"]},
            )
            assert created_trunk.status_code == 200
            assert created_trunk.json()["sip_trunk_id"] == "ST_2"

            created_rule = await client.post(
                "/v1/sip/dispatch-rules",
                headers=admin_hdr,
                json={"name": "r2", "roomPrefix": "sip-", "trunkIds": ["ST_2"]},
            )
            assert created_rule.status_code == 200
            assert created_rule.json()["sip_dispatch_rule_id"] == "SDR_2"

            # 4. Providers list includes on-prem custom presets with no hardcoded static options
            provs_resp = await client.get("/v1/providers?namespace=team-sales", headers=sales_hdr)
            provs = provs_resp.json()
            ids = {p["id"] for p in provs}
            assert {"custom-llm", "custom-stt", "custom-tts"}.issubset(ids)
            for p in provs:
                assert p["namespace"] == "team-sales"
                for cf in p["configFields"]:
                    assert cf["options"] == []

    await redis.aclose()
    await store.close()
