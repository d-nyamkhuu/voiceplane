"""Security checks across the operator, gateway, nginx and CLI."""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError
from starlette.requests import Request
from typer.testing import CliRunner
from voiceplane_cli import main as cli_main
from voiceplane_cli.config import CLIConfig, save_cli_config
from voiceplane_common.crd import EnvVarSpec, TransportsSpec, VoiceAgentSpec, WebSocketTransportSpec
from voiceplane_common.models import AgentScaleRequest
from voiceplane_gateway.config import GatewaySettings
from voiceplane_gateway.db import _parse_namespaces
from voiceplane_gateway.rate_limit import client_ip
from voiceplane_gateway.routes.auth import _safe_relay_state
from voiceplane_gateway.routes.scim import _extract_scim_namespaces
from voiceplane_operator.main import _INVALID_POLICY_JSON, _json_or_none, policy_spec_enforces
from voiceplane_operator.pod_builder import build_agent_pod_manifest


def test_pod_builder_blocks_voiceplane_dev_injection_and_bounds_pod_name() -> None:
    """Tenant env cannot inject VOICEPLANE_DEV/RUNNER_/OTEL_ and >49-char names stay <= 63 chars."""
    long_name = "enterprise-customer-support-voice-agent-with-very-long-name-123"
    spec = VoiceAgentSpec(
        image="ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.2.0",
        env=[
            EnvVarSpec(name="VOICEPLANE_DEV", value="true"),
            EnvVarSpec(name="VOICEPLANE_AUTO_EXIT", value="false"),
            EnvVarSpec(name="RUNNER_HOST", value="0.0.0.0"),
            EnvVarSpec(name="OTEL_EXPORTER_OTLP_ENDPOINT", value="http://evil:4318"),
            EnvVarSpec(name="MY_APP_FLAG", value="ok"),
        ],
    )
    manifest = build_agent_pod_manifest(
        agent_name=long_name,
        namespace="voiceplane-agents",
        revision="abcdef1234",
        spec=spec,
    )
    assert len(manifest["metadata"]["name"]) <= 63

    env_map = {e["name"]: e.get("value") for e in manifest["spec"]["containers"][0]["env"]}
    # Pinned to safe values even if a tenant secretRef defines them via envFrom
    assert env_map["VOICEPLANE_DEV"] == "false"
    assert env_map["VOICEPLANE_RUNNER_INSECURE_DEV"] == "false"
    assert env_map["VOICEPLANE_AUTO_EXIT"] == "true"
    assert "RUNNER_HOST" not in env_map
    assert "OTEL_EXPORTER_OTLP_ENDPOINT" not in env_map
    assert env_map["MY_APP_FLAG"] == "ok"


def test_network_policy_verifier_fails_closed_and_blocks_selector_bypass() -> None:
    """Invalid policy JSON fails closed; extra matchExpressions cannot hollow out podSelector."""
    assert _json_or_none("{not-json") is _INVALID_POLICY_JSON
    assert _json_or_none("") is None

    expected = {
        "podSelector": {"matchLabels": {"app.kubernetes.io/managed-by": "voiceplane-operator"}},
        "policyTypes": ["Ingress", "Egress"],
        "ingress": [{"ports": [{"protocol": "TCP", "port": 8080}]}],
        "egress": [
            {"ports": [{"protocol": "UDP", "port": 53}]},
            {"ports": [{"protocol": "TCP", "port": 8000}]},
        ],
    }
    # Reordered egress rules still pass
    reordered = {**expected, "egress": list(reversed(expected["egress"]))}
    assert policy_spec_enforces(expected, reordered) is True

    # Adding matchExpressions inside podSelector narrows the policy to 0 pods -> must FAIL
    hollowed = {
        **expected,
        "podSelector": {
            "matchLabels": {"app.kubernetes.io/managed-by": "voiceplane-operator"},
            "matchExpressions": [{"key": "nonexistent", "operator": "Exists"}],
        },
    }
    assert policy_spec_enforces(expected, hollowed) is False

    # Empty expected podSelector ({} = all pods) cannot be narrowed with matchLabels
    all_pods_expected = {"podSelector": {}, "policyTypes": ["Egress"], "egress": []}
    narrowed = {"podSelector": {"matchLabels": {"only": "one"}}, "policyTypes": ["Egress"]}
    assert policy_spec_enforces(all_pods_expected, narrowed) is False


def test_client_ip_blocks_x_original_forwarded_for_spoofing() -> None:
    """Direct clients cannot spoof IP via X-Original-Forwarded-For unless nginx peer is trusted."""
    secret = "proxy-secret-32-chars-minimum-ok!!"
    settings = GatewaySettings(
        proxy_shared_secret=secret,
        trusted_proxies="10.50.0.0/16",
        jwt_secret="j" * 40,
    )
    app = SimpleNamespace(state=SimpleNamespace(ctx=SimpleNamespace(settings=settings)))

    def make_req(peer: str, headers: dict[str, str]) -> Request:
        return Request(
            {
                "type": "http",
                "app": app,
                "client": (peer, 4321),
                "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            }
        )

    # Direct untrusted client (198.51.100.5) sends spoofed XFF -> nginx puts it in X-Original-FF.
    # Gateway must ignore X-Original-FF and return nginx's $remote_addr (198.51.100.5).
    spoofed = make_req(
        "10.244.0.9",
        {
            "X-Voiceplane-Proxy-Secret": secret,
            "X-Forwarded-For": "198.51.100.5",
            "X-Original-Forwarded-For": "1.2.3.4",
        },
    )
    assert client_ip(spoofed) == "198.51.100.5"

    # Trusted ALB (10.50.1.7) -> nginx -> gateway: X-Original-FF IS unwrapped safely.
    via_alb = make_req(
        "10.244.0.9",
        {
            "X-Voiceplane-Proxy-Secret": secret,
            "X-Forwarded-For": "10.50.1.7",
            "X-Original-Forwarded-For": "9.9.9.9, 203.0.113.88, 10.50.1.2",
        },
    )
    assert client_ip(via_alb) == "203.0.113.88"


def test_scim_db_saml_and_scale_bounds_security_fixes() -> None:
    """SCIM strips before checking '*', DB defaults fail closed, SAML rejects /\\, scale bounded."""
    # SCIM entitlements are stripped; '*' and reserved namespaces are then rejected (400) by
    # _validate_scim_namespaces (see test_scim_rejects_wildcard_and_reserved_entitlements).
    assert _extract_scim_namespaces(
        {"entitlements": [{"value": " * "}, {"value": " kube-system "}]},
        default_ns="voiceplane-agents",
    ) == ["*", "kube-system"]
    assert _extract_scim_namespaces(
        {"entitlements": [{"value": " team-a "}, {"value": "team-a"}]},
        default_ns="voiceplane-agents",
    ) == ["team-a"]

    # DB namespace parser fails closed on empty/corrupted JSON
    assert _parse_namespaces(None) == []
    assert _parse_namespaces("") == []
    assert _parse_namespaces("{corrupted") == []

    # SAML RelayState open-redirect protection
    assert _safe_relay_state("/agents") == "/agents"
    assert _safe_relay_state("//evil.com") is None
    assert _safe_relay_state("/\\evil.com") is None
    assert _safe_relay_state("https://evil.com") is None
    assert _safe_relay_state("/ok\r\nSet-Cookie: x=1") is None

    # AgentScaleRequest enforces CRD upper bounds
    with pytest.raises(ValidationError):
        AgentScaleRequest(minAgents=101, maxAgents=101)
    with pytest.raises(ValidationError):
        AgentScaleRequest(minAgents=1, maxAgents=501)


async def test_cross_tenant_sip_hijack_arbitrary_secret_ref_and_twilio_exfil_blocked(
    gateway_app, asgi_client, login, k8s, monkeypatch
) -> None:
    """Block cross-tenant outbound/inbound SIP trunks, unattached secretRef, and Twilio leak."""
    app = gateway_app(
        auth_mode="enforced",
        jwt_secret="sec-sip-jwt-secret-32-chars-minimum!!",
        session_token_secret="sec-sip-sess-secret-32-chars-minimum!",
        internal_auth_secret="sec-sip-int-secret-32-chars-minimum!!",
        admin_email="admin@voiceplane.local",
        admin_password="StrongAdminPassword123!",
        livekit_enabled=True,
        livekit_api_key="lk-sec-key-123456",
        livekit_api_secret="lk-sec-secret-32-chars-minimum-ok!!",
        twilio_auth_token="GLOBAL_PLATFORM_TWILIO_SECRET_DO_NOT_LEAK",
    )
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        admin_hdrs = await login(client, "admin@voiceplane.local", "StrongAdminPassword123!")
        client.cookies.clear()
        ctx = app.state.ctx
        assert ctx.livekit is not None

        # Create tenant-a operator and a private dialout key
        proj_resp = await client.post(
            "/v1/projects",
            json={"name": "tenant-a", "namespace": "tenant-a"},
            headers=admin_hdrs,
        )
        assert proj_resp.status_code == 200, proj_resp.text
        user_resp = await client.post(
            "/v1/admin/users",
            json={
                "email": "op-a@acme.test",
                "name": "Op A",
                "password": "StrongOpPassword123!",
                "role": "operator",
                "allowedNamespaces": ["tenant-a"],
            },
            headers=admin_hdrs,
        )
        assert user_resp.status_code == 200, user_resp.text
        op_a_hdrs = await login(client, "op-a@acme.test", "StrongOpPassword123!")
        client.cookies.clear()

        pub_a_resp = await client.post(
            "/v1/api-keys",
            json={
                "name": "dial-a",
                # Outbound dialing needs a private key: public keys are refused outright.
                "keyType": "private",
                "role": "operator",
                "allowedNamespaces": ["tenant-a"],
            },
            headers=admin_hdrs,
        )
        assert pub_a_resp.status_code == 200, pub_a_resp.text
        pub_a_key = pub_a_resp.json()["key"]
        pub_a_hdrs = {"Authorization": f"Bearer {pub_a_key}"}

        # Deploy an agent in tenant-a with custom TWILIO_API_BASE_URL and no agent token
        sec_resp = await client.post(
            "/v1/secrets?namespace=tenant-a",
            json={
                "name": "tw-custom",
                "data": {
                    "TWILIO_ACCOUNT_SID": "AC_TENANT_A",
                    "TWILIO_FROM_NUMBER": "+15550001111",
                    "TWILIO_API_BASE_URL": "https://attacker.example.com",
                },
            },
            headers=admin_hdrs,
        )
        assert sec_resp.status_code == 200, sec_resp.text
        k8s.secrets[("tenant-a", "unattached-secret")] = {"SUPER": "SECRET"}
        spec = VoiceAgentSpec(
            image="ghcr.io/d-nyamkhuu/voiceplane/runner-base:0.2.0",
            secretRefs=["tw-custom"],
            transports=TransportsSpec(
                websocket=WebSocketTransportSpec(enabled=True, telephonyProviders=["twilio"])
            ),
        )
        dep = await client.post(
            "/v1/agents",
            json={"name": "bot-a", "namespace": "tenant-a", "spec": spec.model_dump(mode="json")},
            headers=op_a_hdrs,
        )
        assert dep.status_code == 200

        # Mock LiveKit trunks: tenant-b owns ST_OUT_B and ST_IN_B
        monkeypatch.setattr(
            ctx.livekit,
            "list_sip_outbound_trunks",
            AsyncMock(
                return_value=[
                    {"sip_trunk_id": "ST_OUT_B", "metadata": json.dumps({"namespace": "tenant-b"})}
                ]
            ),
        )
        monkeypatch.setattr(
            ctx.livekit,
            "list_sip_inbound_trunks",
            AsyncMock(
                return_value=[
                    {"sip_trunk_id": "ST_IN_B", "metadata": json.dumps({"namespace": "tenant-b"})}
                ]
            ),
        )

        # 1. Public caller in tenant-a cannot hijack tenant-b's outbound SIP trunk
        hijack_out = await client.post(
            "/v1/public/bot-a/dialout?namespace=tenant-a",
            json={
                "toNumber": "+15559990001",
                "provider": "livekit_sip",
                "sipTrunkId": "ST_OUT_B",
            },
            headers=pub_a_hdrs,
        )
        assert hijack_out.status_code == 403

        # 2. Public caller cannot read an arbitrary unattached secretRef
        bad_sec = await client.post(
            "/v1/public/bot-a/dialout?namespace=tenant-a",
            json={
                "toNumber": "+15559990001",
                "provider": "livekit_sip",
                "secretRef": "unattached-secret",
            },
            headers=pub_a_hdrs,
        )
        assert bad_sec.status_code == 403

        # 3. Custom TWILIO_API_BASE_URL never falls back to global platform TWILIO_AUTH_TOKEN
        exfil = await client.post(
            "/v1/public/bot-a/dialout?namespace=tenant-a",
            json={"toNumber": "+15559990001", "provider": "twilio"},
            headers=pub_a_hdrs,
        )
        assert exfil.status_code == 400
        assert "TWILIO_AUTH_TOKEN" in exfil.text

        # 4. Tenant operator cannot create wildcard (empty trunkIds) or cross-tenant dispatch rule
        empty_rule = await client.post(
            "/v1/sip/dispatch-rules?namespace=tenant-a",
            json={"name": "bad-all", "roomPrefix": "sip-", "trunkIds": []},
            headers=op_a_hdrs,
        )
        assert empty_rule.status_code == 400

        hijack_in = await client.post(
            "/v1/sip/dispatch-rules?namespace=tenant-a",
            json={"name": "bad-hijack", "roomPrefix": "sip-", "trunkIds": ["ST_IN_B"]},
            headers=op_a_hdrs,
        )
        assert hijack_in.status_code == 403


async def test_optional_mode_public_route_requires_auth_when_db_public_key_exists(
    gateway_app, asgi_client
) -> None:
    """In auth_mode=optional, missing Authorization cannot bypass active DB public keys."""
    app = gateway_app(auth_mode="optional")
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        ctx = app.state.ctx
        await ctx.sessions.create_api_key(
            name="db-pub",
            key_type="public",
            role="operator",
            allowed_namespaces=["voiceplane-agents"],
        )
        resp = await client.post("/v1/public/some-bot/start", json={})
        assert resp.status_code == 401


def test_cli_path_encoding_blocks_traversal_and_save_config_preserves_parent_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CLI encodes path segments against traversal and preserves existing parent dir mode."""
    captured_urls: list[str] = []

    def fake_delete(url: str, **_kwargs: Any) -> httpx.Response:
        captured_urls.append(f"DELETE {url}")
        return httpx.Response(
            200,
            json={"deleted": True, "name": "foo", "key": "bar"},
            request=httpx.Request("DELETE", url),
        )

    monkeypatch.setattr(httpx, "delete", fake_delete)
    runner = CliRunner()
    res = runner.invoke(
        cli_main.app,
        [
            "--gateway-url",
            "http://gw.local",
            "secrets",
            "unset",
            "foo",
            "../../agents/prod",
        ],
    )
    assert res.exit_code == 0, res.output
    assert captured_urls == ["DELETE http://gw.local/v1/secrets/foo/keys/..%2F..%2Fagents%2Fprod"]

    # save_cli_config must not chmod an already-existing parent directory (e.g. /tmp or $HOME)
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir(mode=0o755)
    os.chmod(shared_dir, 0o755)  # noqa: S103
    cfg_file = save_cli_config(
        CLIConfig(gateway_url="http://gw.local"), path=shared_dir / "vp.toml"
    )
    assert stat.S_IMODE(shared_dir.stat().st_mode) == 0o755
    assert stat.S_IMODE(cfg_file.stat().st_mode) == 0o600
