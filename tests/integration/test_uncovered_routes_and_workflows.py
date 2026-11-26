"""Integration tests for previously uncovered Gateway routes and telephony/webhook workflows."""

from __future__ import annotations

import base64
import hashlib
import json
import time
from typing import Any
from unittest.mock import AsyncMock

import httpx
import jwt
from voiceplane_common.constants import TransportType
from voiceplane_common.crd import (
    SipTransportSpec,
    TransportsSpec,
    VoiceAgentSpec,
    WebSocketTransportSpec,
)
from voiceplane_common.models import PodSummary
from voiceplane_common.state import active_session_key
from voiceplane_gateway.session_lifecycle import client_session_token_key
from voiceplane_gateway.webhooks import deliver_single_webhook


def _base_settings(**extra: Any) -> dict[str, Any]:
    return {
        "auth_mode": "enforced",
        "jwt_secret": "cov-jwt-secret-32-chars-minimum-ok!!",
        "session_token_secret": "cov-sess-secret-32-chars-minimum-ok!",
        "internal_auth_secret": "cov-internal-secret-32-chars-min-ok!",
        "gateway_public_url": "https://voice.acme.example",
        "admin_email": "admin@voiceplane.local",
        "admin_password": "StrongAdminPassword123!",
        **extra,
    }


async def test_overview_and_scim_discovery_endpoints(gateway_app, asgi_client, login, k8s) -> None:
    app = gateway_app(**_base_settings())
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        admin_hdrs = await login(client, "admin@voiceplane.local", "StrongAdminPassword123!")

        spec = VoiceAgentSpec(image="ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.1.0")
        dep = await client.post(
            "/v1/agents",
            json={"name": "ov-bot", "spec": spec.model_dump(mode="json")},
            headers=admin_hdrs,
        )
        assert dep.status_code == 200
        k8s.pods["ov-bot-pod-1"] = PodSummary(
            name="ov-bot-pod-1",
            agentName="ov-bot",
            namespace="voiceplane-agents",
            revision=dep.json()["revision"],
            state="warm",
            podIp="10.244.0.10",
            ready=True,
        )

        ov = await client.get("/v1/overview?namespace=voiceplane-agents", headers=admin_hdrs)
        assert ov.status_code == 200
        data = ov.json()
        assert data["totalAgents"] == 1
        assert data["warmPods"] == 1
        assert data["defaultRunnerImage"]

        auth_cfg = await client.get("/auth/config")
        assert auth_cfg.status_code == 200
        assert auth_cfg.json()["gatewayPublicUrl"] == "https://voice.acme.example"

        # SCIM 2.0 discovery schemas & resource types require a SCIM bearer token
        tok_resp = await client.post(
            "/v1/admin/scim-tokens",
            json={"name": "scim-disco"},
            headers=admin_hdrs,
        )
        assert tok_resp.status_code == 200
        scim_hdr = {"Authorization": f"Bearer {tok_resp.json()['token']}"}

        rt = await client.get("/scim/v2/ResourceTypes", headers=scim_hdr)
        assert rt.status_code == 200
        assert any(r["id"] == "User" for r in rt.json()["Resources"])

        schemas = await client.get("/scim/v2/Schemas", headers=scim_hdr)
        assert schemas.status_code == 200
        assert schemas.json()["totalResults"] >= 1


async def test_session_transfer_cold_warm_direct_sip_and_public_token(
    gateway_app, asgi_client, login, redis, monkeypatch
) -> None:
    app = gateway_app(
        **_base_settings(
            livekit_enabled=True,
            livekit_api_key="lk-tr-key-123456",
            livekit_api_secret="lk-tr-secret-32-chars-minimum-ok!!",
        )
    )
    transfer_calls: list[dict[str, Any]] = []
    consult_calls: list[dict[str, Any]] = []
    runner_cmds: list[tuple[str, dict[str, Any]]] = []

    async def fake_post_runner(_ctx, _ns, _pod, _url, path: str, payload: dict[str, Any]):
        runner_cmds.append((path, payload))
        return httpx.Response(200, json={"transferred": True})

    monkeypatch.setattr("voiceplane_gateway.routes.public.post_runner_command", fake_post_runner)

    async with app.router.lifespan_context(app), asgi_client(app) as client:
        admin_hdrs = await login(client, "admin@voiceplane.local", "StrongAdminPassword123!")
        ctx = app.state.ctx
        assert ctx.livekit is not None

        async def fake_list_parts(_room: str) -> list[dict[str, object]]:
            return [
                {"identity": "agent-tr-bot-123", "kind": "STANDARD"},
                {"identity": "sip_+15551112222", "kind": "SIP"},
            ]

        async def fake_transfer(**kwargs: Any) -> dict[str, object]:
            transfer_calls.append(kwargs)
            return {"ok": True}

        async def fake_create_part(**kwargs: Any) -> dict[str, object]:
            consult_calls.append(kwargs)
            return {"participant_identity": kwargs["participant_identity"]}

        monkeypatch.setattr(ctx.livekit, "list_participants", fake_list_parts)
        monkeypatch.setattr(ctx.livekit, "transfer_sip_participant", fake_transfer)
        monkeypatch.setattr(ctx.livekit, "create_sip_participant", fake_create_part)
        monkeypatch.setattr(
            ctx.livekit,
            "list_sip_outbound_trunks",
            AsyncMock(
                return_value=[
                    {
                        "sip_trunk_id": "ST_OUT_1",
                        "metadata": json.dumps({"namespace": "voiceplane-agents"}),
                    }
                ]
            ),
        )

        # 1. Cold LiveKit SIP transfer resolves SIP participant automatically
        await ctx.sessions.create_session(
            session_id="sess-lk-cold",
            agent_name="tr-bot",
            namespace="voiceplane-agents",
            pod_name="tr-pod-1",
            revision="rev1",
            transport=TransportType.LIVEKIT.value,
            metadata={"roomName": "voiceplane-agents_tr-bot-1"},
        )
        cold = await client.post(
            "/v1/sessions/sess-lk-cold/transfer",
            json={"transferTo": "tel:+18005551212", "mode": "cold", "playDialtone": True},
            headers=admin_hdrs,
        )
        assert cold.status_code == 200, cold.text
        assert cold.json()["transferred"] is True
        assert cold.json()["provider"] == "livekit_sip"
        assert transfer_calls[0]["participant_identity"] == "sip_+15551112222"
        assert transfer_calls[0]["transfer_to"] == "tel:+18005551212"

        tl = await client.get("/v1/sessions/sess-lk-cold/timeline", headers=admin_hdrs)
        assert any(e["eventType"] == "session.transferred" for e in tl.json()["events"])

        # 2. Warm LiveKit SIP transfer via public endpoint authenticated with sessionToken
        await ctx.sessions.create_session(
            session_id="sess-lk-warm",
            agent_name="tr-bot",
            namespace="voiceplane-agents",
            pod_name="tr-pod-2",
            revision="rev1",
            transport=TransportType.LIVEKIT.value,
            metadata={"roomName": "voiceplane-agents_tr-bot-2", "sipTrunkId": "ST_OUT_1"},
        )
        await redis.set(client_session_token_key("sess-lk-warm"), "sess-tok-warm-abc")
        tok_hdrs = {"Authorization": "Bearer sess-tok-warm-abc"}
        # The browser-held sessionToken cannot dial arbitrary numbers (S1 toll fraud): without
        # a per-agent allowlist entry the transfer is refused and nothing is dialled.
        denied = await client.post(
            "/v1/public/tr-bot/sessions/sess-lk-warm/transfer",
            json={"transferTo": "+18005559999", "mode": "warm"},
            headers=tok_hdrs,
        )
        assert denied.status_code == 403, denied.text
        assert consult_calls == []

        await ctx.k8s.upsert_agent(
            "tr-bot",
            VoiceAgentSpec(
                image="bot:1",
                transports=TransportsSpec(transferAllowlist=["+1800555*"]),
            ),
            namespace="voiceplane-agents",
        )
        off_list = await client.post(
            "/v1/public/tr-bot/sessions/sess-lk-warm/transfer",
            json={"transferTo": "+19005550000", "mode": "cold"},
            headers=tok_hdrs,
        )
        assert off_list.status_code == 403, off_list.text
        hdr_inject = await client.post(
            "/v1/public/tr-bot/sessions/sess-lk-warm/transfer",
            json={"transferTo": "+18005559999", "mode": "warm", "headers": {"X-A": "b"}},
            headers=tok_hdrs,
        )
        assert hdr_inject.status_code == 403, hdr_inject.text
        bad_format = await client.post(
            "/v1/public/tr-bot/sessions/sess-lk-warm/transfer",
            json={"transferTo": "http://evil.example/", "mode": "warm"},
            headers=tok_hdrs,
        )
        assert bad_format.status_code == 422, bad_format.text
        assert consult_calls == [] and len(transfer_calls) == 1

        warm = await client.post(
            "/v1/public/tr-bot/sessions/sess-lk-warm/transfer",
            json={"transferTo": "+18005559999", "mode": "warm"},
            headers=tok_hdrs,
        )
        assert warm.status_code == 200, warm.text
        assert warm.json()["mode"] == "warm"
        assert consult_calls[0]["sip_trunk_id"] == "ST_OUT_1"
        assert consult_calls[0]["sip_call_to"] == "+18005559999"

        # 3. Direct SIP transfer forwards signed /transfer to runner pod
        await ctx.sessions.create_session(
            session_id="sess-sip-1",
            agent_name="sip-bot",
            namespace="voiceplane-agents",
            pod_name="sip-pod-1",
            revision="rev1",
            transport=TransportType.SIP.value,
            metadata={},
        )
        await redis.set(
            active_session_key("sess-sip-1"),
            json.dumps(
                {
                    "podName": "sip-pod-1",
                    "namespace": "voiceplane-agents",
                    "agentName": "sip-bot",
                    "revision": "rev1",
                    "podIp": "10.0.0.55",
                    "runnerPort": 8080,
                }
            ),
        )
        direct = await client.post(
            "/v1/sessions/sess-sip-1/transfer",
            json={"transferTo": "sip:support@pbx.example", "mode": "cold"},
            headers=admin_hdrs,
        )
        assert direct.status_code == 200, direct.text
        assert direct.json()["provider"] == "sip"
        assert runner_cmds[-1] == (
            "/transfer",
            {"transferTo": "sip:support@pbx.example", "mode": "cold", "headers": {}},
        )

        # 4. Unsupported transport returns 400; completed session returns 409
        await ctx.sessions.create_session(
            session_id="sess-ws-1",
            agent_name="ws-bot",
            namespace="voiceplane-agents",
            pod_name="ws-pod-1",
            revision="rev1",
            transport=TransportType.WEBSOCKET.value,
            metadata={},
        )
        bad_tr = await client.post(
            "/v1/sessions/sess-ws-1/transfer",
            json={"transferTo": "+15550001111"},
            headers=admin_hdrs,
        )
        assert bad_tr.status_code == 400

        await ctx.sessions.complete_session("sess-ws-1", status="completed")
        inactive = await client.post(
            "/v1/sessions/sess-ws-1/transfer",
            json={"transferTo": "+15550001111"},
            headers=admin_hdrs,
        )
        assert inactive.status_code == 409


async def test_gateway_session_dtmf_route_and_inactive_rejection(
    gateway_app, asgi_client, login, redis, monkeypatch
) -> None:
    app = gateway_app(**_base_settings())
    sent_cmds: list[tuple[str, dict[str, Any]]] = []

    async def fake_post_runner(_ctx, _ns, _pod, _url, path: str, payload: dict[str, Any]):
        sent_cmds.append((path, payload))
        return httpx.Response(200, json={"sent": True})

    monkeypatch.setattr("voiceplane_gateway.routes.private.post_runner_command", fake_post_runner)

    async with app.router.lifespan_context(app), asgi_client(app) as client:
        admin_hdrs = await login(client, "admin@voiceplane.local", "StrongAdminPassword123!")
        ctx = app.state.ctx

        await ctx.sessions.create_session(
            session_id="sess-dtmf-1",
            agent_name="ivr-bot",
            namespace="voiceplane-agents",
            pod_name="ivr-pod-1",
            revision="rev1",
            transport=TransportType.LIVEKIT.value,
            metadata={},
        )
        await redis.set(
            active_session_key("sess-dtmf-1"),
            json.dumps(
                {
                    "podName": "ivr-pod-1",
                    "namespace": "voiceplane-agents",
                    "agentName": "ivr-bot",
                    "revision": "rev1",
                    "podIp": "10.0.0.77",
                    "runnerPort": 8080,
                }
            ),
        )

        res = await client.post(
            "/v1/sessions/sess-dtmf-1/dtmf",
            json={"digits": "123#"},
            headers=admin_hdrs,
        )
        assert res.status_code == 200, res.text
        assert res.json() == {"sessionId": "sess-dtmf-1", "sent": True, "digits": "123#"}
        assert sent_cmds == [("/dtmf", {"digits": "123#"})]

        tl = await client.get("/v1/sessions/sess-dtmf-1/timeline", headers=admin_hdrs)
        assert any(e["eventType"] == "dtmf.sent" for e in tl.json()["events"])

        await ctx.sessions.complete_session("sess-dtmf-1", status="completed")
        inactive = await client.post(
            "/v1/sessions/sess-dtmf-1/dtmf",
            json={"digits": "9"},
            headers=admin_hdrs,
        )
        assert inactive.status_code == 409


async def test_outbound_dialout_livekit_twilio_telnyx_and_public_route(
    gateway_app, asgi_client, login, register_warm_pod, k8s, monkeypatch
) -> None:
    app = gateway_app(
        **_base_settings(
            livekit_enabled=True,
            livekit_api_key="lk-dial-key-123456",
            livekit_api_secret="lk-dial-secret-32-chars-minimum-ok!",
        )
    )
    monkeypatch.setattr(
        "voiceplane_gateway.routes.public._activate_claimed_pod",
        AsyncMock(return_value=None),
    )

    outbound_http_calls: list[tuple[str, dict[str, Any]]] = []

    class _FakeSafeClient:
        async def __aenter__(self) -> _FakeSafeClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            outbound_http_calls.append((url, kwargs))
            if "twilio.com" in url:
                return httpx.Response(
                    201,
                    json={"sid": "CA_TWILIO_123", "status": "queued"},
                    request=httpx.Request("POST", url),
                )
            return httpx.Response(
                200,
                json={"data": {"call_control_id": "v3:telnyx-ctrl-99"}},
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr(
        "voiceplane_gateway.routes.public.safe_async_client",
        lambda *_a, **_k: _FakeSafeClient(),
    )

    async with app.router.lifespan_context(app), asgi_client(app) as client:
        admin_hdrs = await login(client, "admin@voiceplane.local", "StrongAdminPassword123!")
        ctx = app.state.ctx
        assert ctx.livekit is not None

        monkeypatch.setattr(
            ctx.livekit,
            "list_sip_outbound_trunks",
            AsyncMock(
                return_value=[
                    {
                        "sip_trunk_id": "ST_OUT_99",
                        "metadata": json.dumps({"namespace": "voiceplane-agents"}),
                    }
                ]
            ),
        )
        monkeypatch.setattr(
            ctx.livekit,
            "create_sip_participant",
            AsyncMock(
                return_value={"sip_call_id": "SCL_777", "participant_identity": "pstn-callee"}
            ),
        )

        k8s.secrets[("voiceplane-agents", "carrier-creds")] = {
            "TWILIO_ACCOUNT_SID": "AC123",
            "TWILIO_AUTH_TOKEN": "tw-secret",
            "TWILIO_FROM_NUMBER": "+15550000001",
            "TELNYX_API_KEY": "KEY_TEL_1",
            "TELNYX_CONNECTION_ID": "CONN_1",
            "TELNYX_FROM_NUMBER": "+15550000002",
        }
        spec = VoiceAgentSpec(
            image="ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.1.0",
            secretRefs=["carrier-creds"],
            transports=TransportsSpec(
                websocket=WebSocketTransportSpec(
                    enabled=True, telephonyProviders=["twilio", "telnyx"]
                ),
                sip=SipTransportSpec(enabled=True, domain="sip.acme.test"),
            ),
        )
        dep = await client.post(
            "/v1/agents",
            json={"name": "multi-dial", "spec": spec.model_dump(mode="json")},
            headers=admin_hdrs,
        )
        assert dep.status_code == 200
        rev = dep.json()["revision"]

        # Create public API key for POST /v1/public/{agent}/dialout
        pub_key = (
            await client.post(
                "/v1/api-keys",
                json={
                    "name": "dial-pub",
                    "keyType": "public",
                    "role": "operator",
                    "allowedNamespaces": ["voiceplane-agents"],
                },
                headers=admin_hdrs,
            )
        ).json()["key"]
        pub_hdrs = {"Authorization": f"Bearer {pub_key}"}

        # 1. LiveKit SIP outbound dialout via public route
        await register_warm_pod(
            "voiceplane-agents", "multi-dial", rev, "dial-lk-pod", pod_ip="10.0.0.10", current=True
        )
        lk_res = await client.post(
            "/v1/public/multi-dial/dialout",
            json={
                "toNumber": "+15559990001",
                "fromNumber": "+15550000000",
                "provider": "livekit_sip",
                "sipTrunkId": "ST_OUT_99",
            },
            headers=pub_hdrs,
        )
        assert lk_res.status_code == 200, lk_res.text
        lk_body = lk_res.json()
        assert lk_body["provider"] == "livekit_sip"
        assert lk_body["callId"] == "SCL_777"
        assert lk_body["roomName"]

        # 2. Twilio outbound dialout
        tw_res = await client.post(
            "/v1/agents/multi-dial/dialout",
            json={"toNumber": "+15559990002", "provider": "twilio"},
            headers=admin_hdrs,
        )
        assert tw_res.status_code == 200, tw_res.text
        assert tw_res.json()["callId"] == "CA_TWILIO_123"
        assert "Accounts/AC123/Calls.json" in outbound_http_calls[0][0]

        # 3. Telnyx outbound dialout
        tx_res = await client.post(
            "/v1/agents/multi-dial/dialout",
            json={"toNumber": "+15559990003", "provider": "telnyx", "body": {"leadId": "L42"}},
            headers=admin_hdrs,
        )
        assert tx_res.status_code == 200, tx_res.text
        assert tx_res.json()["callId"] == "v3:telnyx-ctrl-99"
        assert outbound_http_calls[1][0] == "https://api.telnyx.com/v2/calls"


async def test_sip_trunks_outbound_trunks_dispatch_rules_and_tenant_isolation(
    gateway_app, asgi_client, login, monkeypatch
) -> None:
    app = gateway_app(
        **_base_settings(
            livekit_enabled=True,
            livekit_api_key="lk-sip-crud-12345",
            livekit_api_secret="lk-sip-crud-secret-32-chars-min-ok!",
        )
    )
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        admin_hdrs = await login(client, "admin@voiceplane.local", "StrongAdminPassword123!")
        ctx = app.state.ctx
        assert ctx.livekit is not None

        # Create second org + scoped org admin
        p = await client.post(
            "/v1/projects",
            json={"name": "team-beta", "namespace": "team-beta"},
            headers=admin_hdrs,
        )
        assert p.status_code == 200
        await client.post(
            "/v1/admin/users",
            json={
                "email": "beta-admin@voiceplane.local",
                "name": "Beta Admin",
                "password": "BetaAdminPassword123!",
                "role": "admin",
                "allowedNamespaces": ["team-beta"],
            },
            headers=admin_hdrs,
        )
        beta_hdrs = await login(client, "beta-admin@voiceplane.local", "BetaAdminPassword123!")

        inbound_store = [
            {
                "sip_trunk_id": "ST_IN_DEFAULT",
                "name": "default-in",
                "metadata": json.dumps({"namespace": "voiceplane-agents"}),
            },
            {
                "sip_trunk_id": "ST_IN_BETA",
                "name": "beta-in",
                "metadata": json.dumps({"namespace": "team-beta"}),
            },
        ]
        outbound_store: list[dict[str, object]] = []
        rules_store = [
            {
                "sip_dispatch_rule_id": "SDR_DEFAULT",
                "name": "default-rule",
                "metadata": json.dumps({"namespace": "voiceplane-agents"}),
            },
            {
                "sip_dispatch_rule_id": "SDR_BETA",
                "name": "beta-rule",
                "metadata": json.dumps({"namespace": "team-beta"}),
            },
        ]

        async def fake_create_out(**kwargs: Any) -> dict[str, object]:
            item = {
                "sip_trunk_id": "ST_OUT_BETA",
                "name": kwargs["name"],
                "address": kwargs["address"],
                "metadata": kwargs["metadata"],
            }
            outbound_store.append(item)
            return item

        monkeypatch.setattr(
            ctx.livekit,
            "list_sip_inbound_trunks",
            AsyncMock(side_effect=lambda: list(inbound_store)),
        )
        monkeypatch.setattr(
            ctx.livekit,
            "list_sip_outbound_trunks",
            AsyncMock(side_effect=lambda: list(outbound_store)),
        )
        monkeypatch.setattr(ctx.livekit, "create_sip_outbound_trunk", fake_create_out)
        monkeypatch.setattr(
            ctx.livekit,
            "delete_sip_trunk",
            AsyncMock(return_value={"deleted": True}),
        )
        monkeypatch.setattr(
            ctx.livekit, "list_sip_dispatch_rules", AsyncMock(side_effect=lambda: list(rules_store))
        )
        monkeypatch.setattr(
            ctx.livekit, "delete_sip_dispatch_rule", AsyncMock(return_value={"deleted": True})
        )

        # Org admin creates, lists, and deletes their own outbound trunk
        c_out = await client.post(
            "/v1/sip/outbound-trunks?namespace=team-beta",
            json={"name": "beta-carrier", "address": "sip.carrier.test", "numbers": ["+1555123"]},
            headers=beta_hdrs,
        )
        assert c_out.status_code == 200, c_out.text
        l_out = await client.get("/v1/sip/outbound-trunks", headers=beta_hdrs)
        assert l_out.status_code == 200
        assert [x["sip_trunk_id"] for x in l_out.json()] == ["ST_OUT_BETA"]

        # Cross-tenant delete MUST fail with 403
        bad_in = await client.delete("/v1/sip/trunks/ST_IN_DEFAULT", headers=beta_hdrs)
        assert bad_in.status_code == 403
        bad_rule = await client.delete("/v1/sip/dispatch-rules/SDR_DEFAULT", headers=beta_hdrs)
        assert bad_rule.status_code == 403

        # Same-tenant deletes succeed
        assert (
            await client.delete("/v1/sip/trunks/ST_IN_BETA", headers=beta_hdrs)
        ).status_code == 200
        assert (
            await client.delete("/v1/sip/outbound-trunks/ST_OUT_BETA", headers=beta_hdrs)
        ).status_code == 200
        assert (
            await client.delete("/v1/sip/dispatch-rules/SDR_BETA", headers=beta_hdrs)
        ).status_code == 200


async def test_public_livekit_webhook_delete_project_and_webhook_retries(
    gateway_app, asgi_client, login, register_warm_pod, k8s, monkeypatch
) -> None:
    lk_key = "lk-pub-wh-key-123"
    lk_secret = "lk-pub-wh-secret-32-chars-min-ok!!"
    app = gateway_app(
        **_base_settings(
            livekit_enabled=True,
            livekit_api_key=lk_key,
            livekit_api_secret=lk_secret,
        )
    )
    monkeypatch.setattr(
        "voiceplane_gateway.routes.public._activate_claimed_pod",
        AsyncMock(return_value=None),
    )

    async with app.router.lifespan_context(app), asgi_client(app) as client:
        admin_hdrs = await login(client, "admin@voiceplane.local", "StrongAdminPassword123!")
        ctx = app.state.ctx

        # 1. Public LiveKit webhook alias (/v1/public/webhooks/livekit) dispatches warm pod
        spec = VoiceAgentSpec(image="ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.1.0")
        dep = await client.post(
            "/v1/agents",
            json={"name": "pub-lk-bot", "spec": spec.model_dump(mode="json")},
            headers=admin_hdrs,
        )
        await register_warm_pod(
            "voiceplane-agents",
            "pub-lk-bot",
            dep.json()["revision"],
            "pub-lk-pod-1",
            pod_ip="10.244.2.5",
            current=True,
        )
        payload = {
            "event": "participant_joined",
            "room": {
                "name": "sip-public-alias-1",
                "metadata": json.dumps(
                    {"agentName": "pub-lk-bot", "namespace": "voiceplane-agents"}
                ),
            },
            "participant": {"identity": "sip_+15554443333", "kind": "SIP"},
        }
        raw = json.dumps(payload).encode("utf-8")
        sha = base64.b64encode(hashlib.sha256(raw).digest()).decode("ascii")
        now = int(time.time())
        lk_jwt = jwt.encode(
            {"iss": lk_key, "nbf": now - 5, "exp": now + 60, "sha256": sha},
            lk_secret,
            algorithm="HS256",
        )
        wh = await client.post(
            "/v1/public/webhooks/livekit",
            content=raw,
            headers={"Authorization": lk_jwt, "Content-Type": "application/json"},
        )
        assert wh.status_code == 200 and wh.json()["dispatched"] is True

        # 2. DELETE /v1/projects/{id} cleans up tenant agents + revisions
        proj = (
            await client.post(
                "/v1/projects",
                json={"name": "cleanup-org", "namespace": "cleanup-org"},
                headers=admin_hdrs,
            )
        ).json()
        await client.post(
            "/v1/agents",
            json={
                "name": "ephemeral-bot",
                "namespace": "cleanup-org",
                "spec": spec.model_dump(mode="json"),
            },
            headers=admin_hdrs,
        )
        assert ("cleanup-org", "ephemeral-bot") in k8s.agents
        del_p = await client.delete(f"/v1/projects/{proj['id']}", headers=admin_hdrs)
        assert del_p.status_code == 200
        assert del_p.json() == {"deleted": True, "namespaceDeleted": True}
        assert ("cleanup-org", "ephemeral-bot") not in k8s.agents
        assert await ctx.sessions.list_agent_revisions("cleanup-org", "ephemeral-bot") == []

        # 3. POST /v1/webhooks/{id}/test + deliver_single_webhook backoff retry
        hook = (
            await client.post(
                "/v1/webhooks",
                json={
                    "name": "retry-hook",
                    "url": "https://hooks.acme.example/events",
                    "namespace": "voiceplane-agents",
                },
                headers=admin_hdrs,
            )
        ).json()

        attempts_seen = 0

        async def flaky_post(
            *_args: Any, **_kwargs: Any
        ) -> tuple[bool, int | None, str | None, bool]:
            nonlocal attempts_seen
            attempts_seen += 1
            if attempts_seen == 1:
                return False, 503, "HTTP 503", True
            return True, 200, None, False

        monkeypatch.setattr("voiceplane_gateway.webhooks.attempt_webhook_post", flaky_post)
        monkeypatch.setattr("voiceplane_gateway.webhooks._RETRY_BACKOFF_SECONDS", (0.01, 0.01))

        ok, code, err = await deliver_single_webhook(
            ctx,
            hook["id"],
            hook["url"],
            hook["secret"],
            "session.completed",
            {"sessionId": "s-retry"},
            max_attempts=3,
        )
        assert (ok, code, err) == (True, 200, None)
        assert attempts_seen == 2
        deliveries = (
            await client.get(f"/v1/webhooks/{hook['id']}/deliveries", headers=admin_hdrs)
        ).json()
        assert deliveries[0]["attempts"] == 2 and deliveries[0]["success"] is True

        # POST /v1/webhooks/{id}/test executes single-attempt test delivery
        test_resp = await client.post(f"/v1/webhooks/{hook['id']}/test", headers=admin_hdrs)
        assert test_resp.status_code == 200
        assert test_resp.json()["success"] is True
        assert test_resp.json()["statusCode"] == 200
