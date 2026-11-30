"""Public data-plane routes enforce the RBAC table, and dialout never borrows platform Twilio creds.

- ``viewer`` principals (dashboard session or ``sk_`` key) cannot start sessions, dial out, or
  transfer calls through ``/v1/public/*``: those are ``operator`` actions.
- Public (``pk_``) keys ship inside client apps, so they cannot dial out at all, and their
  transfers are held to the agent's ``transferAllowlist`` like a browser ``sessionToken``.
- ``VOICEPLANE_TWILIO_AUTH_TOKEN`` only verifies inbound signatures; a tenant secret without its
  own ``TWILIO_AUTH_TOKEN`` gets a 400, never the platform token.
"""

from __future__ import annotations

from typing import Any

import httpx
import voiceplane_gateway.routes.public as public_routes
from voiceplane_common.constants import TransportType
from voiceplane_common.crd import TransportsSpec, VoiceAgentSpec, WebSocketTransportSpec

ADMIN_EMAIL = "admin@voiceplane.local"
ADMIN_PASSWORD = "StrongAdminPassword123!"
PLATFORM_TWILIO_TOKEN = "PLATFORM_TWILIO_TOKEN_NEVER_SENT"


def _app(gateway_app: Any) -> Any:
    return gateway_app(
        auth_mode="enforced",
        jwt_secret="roles-jwt-secret-32-chars-minimum!!!!",
        session_token_secret="roles-sess-secret-32-chars-minimum!!!",
        internal_auth_secret="roles-int-secret-32-chars-minimum!!!!",
        admin_email=ADMIN_EMAIL,
        admin_password=ADMIN_PASSWORD,
        twilio_auth_token=PLATFORM_TWILIO_TOKEN,
    )


def _mock_twilio(monkeypatch: Any) -> list[httpx.Request]:
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(201, json={"sid": "CA123", "status": "queued"})

    monkeypatch.setattr(
        public_routes,
        "safe_async_client",
        lambda *a, **k: httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )
    return sent


async def _key(client: Any, admin: dict[str, str], key_type: str, role: str) -> dict[str, str]:
    resp = await client.post(
        "/v1/api-keys",
        json={
            "name": f"{key_type}-{role}",
            "keyType": key_type,
            "role": role,
            "allowedNamespaces": ["tenant-a"],
        },
        headers=admin,
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['key']}"}


async def _setup_tenant(client: Any, login: Any, twilio_data: dict[str, str]) -> dict[str, Any]:
    admin = await login(client, ADMIN_EMAIL, ADMIN_PASSWORD)
    client.cookies.clear()
    proj = await client.post(
        "/v1/projects", json={"name": "tenant-a", "namespace": "tenant-a"}, headers=admin
    )
    assert proj.status_code == 200, proj.text
    user = await client.post(
        "/v1/admin/users",
        json={
            "email": "viewer@a.test",
            "name": "Viewer",
            "password": "StrongViewerPass123!",
            "role": "viewer",
            "allowedNamespaces": ["tenant-a"],
        },
        headers=admin,
    )
    assert user.status_code == 200, user.text
    sec = await client.post(
        "/v1/secrets?namespace=tenant-a", json={"name": "tw", "data": twilio_data}, headers=admin
    )
    assert sec.status_code == 200, sec.text
    spec = VoiceAgentSpec(
        image="ghcr.io/example/runner:1",
        secretRefs=["tw"],
        transports=TransportsSpec(
            websocket=WebSocketTransportSpec(enabled=True, telephonyProviders=["twilio"]),
            transferAllowlist=["+1800555*"],
        ),
    )
    dep = await client.post(
        "/v1/agents",
        json={"name": "bot-a", "namespace": "tenant-a", "spec": spec.model_dump(mode="json")},
        headers=admin,
    )
    assert dep.status_code == 200, dep.text
    keys = {
        "viewer_sk": await _key(client, admin, "private", "viewer"),
        "operator_sk": await _key(client, admin, "private", "operator"),
        "operator_pk": await _key(client, admin, "public", "operator"),
    }
    client.cookies.clear()
    viewer = await login(client, "viewer@a.test", "StrongViewerPass123!")
    client.cookies.clear()
    return {"admin": admin, "viewer": viewer, **keys}


TENANT_TWILIO = {
    "TWILIO_ACCOUNT_SID": "AC_TENANT",
    "TWILIO_AUTH_TOKEN": "tenant-token",
    "TWILIO_FROM_NUMBER": "+15550001111",
}
DIAL = {"toNumber": "+19005550100", "provider": "twilio"}


async def test_viewers_and_public_keys_cannot_dial_out(
    gateway_app, asgi_client, login, k8s, monkeypatch
) -> None:
    sent = _mock_twilio(monkeypatch)
    app = _app(gateway_app)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        h = await _setup_tenant(client, login, TENANT_TWILIO)
        url = "/v1/public/bot-a/dialout?namespace=tenant-a"

        for who in ("viewer", "viewer_sk"):
            resp = await client.post(url, json=DIAL, headers=h[who])
            client.cookies.clear()
            assert resp.status_code == 403, (who, resp.text)
            assert "requires 'operator'" in resp.text
        pk = await client.post(url, json=DIAL, headers=h["operator_pk"])
        assert pk.status_code == 403, pk.text
        assert "public API key" in pk.text
        assert sent == []

        ok = await client.post(url, json=DIAL, headers=h["operator_sk"])
        assert ok.status_code == 200, ok.text
        assert len(sent) == 1
        assert (
            sent[0].headers["authorization"]
            == httpx.BasicAuth("AC_TENANT", "tenant-token")._auth_header
        )


async def test_viewers_cannot_start_sessions_on_public_routes(
    gateway_app, asgi_client, login, k8s, monkeypatch
) -> None:
    _mock_twilio(monkeypatch)
    app = _app(gateway_app)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        h = await _setup_tenant(client, login, TENANT_TWILIO)
        for url in (
            "/v1/public/bot-a/start?namespace=tenant-a",
            "/v1/public/orgs/tenant-a/bot-a/start",
        ):
            for who in ("viewer", "viewer_sk"):
                resp = await client.post(url, json={}, headers=h[who])
                client.cookies.clear()
                assert resp.status_code == 403, (url, who, resp.text)
                assert "requires 'operator'" in resp.text


async def test_public_transfer_role_and_public_key_allowlist(
    gateway_app, asgi_client, login, k8s, monkeypatch
) -> None:
    executed: list[str] = []

    async def fake_execute(_ctx, _request, _principal, session, req):
        executed.append(req.transferTo)
        return {
            "transferred": True,
            "sessionId": session.sessionId,
            "mode": req.mode,
            "transferTo": req.transferTo,
            "provider": "test",
        }

    monkeypatch.setattr(public_routes, "execute_session_transfer", fake_execute)
    app = _app(gateway_app)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        h = await _setup_tenant(client, login, TENANT_TWILIO)
        await app.state.ctx.sessions.create_session(
            session_id="sess-tr",
            agent_name="bot-a",
            namespace="tenant-a",
            pod_name="bot-a-pod",
            revision="rev1",
            transport=TransportType.WEBSOCKET.value,
            metadata={},
        )
        url = "/v1/public/bot-a/sessions/sess-tr/transfer"
        off_list = {"transferTo": "+19005550000", "mode": "cold"}

        for who in ("viewer", "viewer_sk"):
            resp = await client.post(url, json=off_list, headers=h[who])
            client.cookies.clear()
            assert resp.status_code == 403, (who, resp.text)
            assert "requires 'operator'" in resp.text

        # A public key is held to the allowlist and cannot inject SIP headers.
        pk_off = await client.post(url, json=off_list, headers=h["operator_pk"])
        assert pk_off.status_code == 403, pk_off.text
        assert "transferAllowlist" in pk_off.text
        pk_hdr = await client.post(
            url,
            json={"transferTo": "+18005550001", "mode": "cold", "headers": {"X-A": "b"}},
            headers=h["operator_pk"],
        )
        assert pk_hdr.status_code == 403, pk_hdr.text
        assert executed == []

        pk_ok = await client.post(
            url, json={"transferTo": "+18005550001", "mode": "cold"}, headers=h["operator_pk"]
        )
        assert pk_ok.status_code == 200, pk_ok.text
        sk_ok = await client.post(url, json=off_list, headers=h["operator_sk"])
        assert sk_ok.status_code == 200, sk_ok.text
        assert executed == ["+18005550001", "+19005550000"]


async def test_twilio_dialout_never_falls_back_to_platform_token(
    gateway_app, asgi_client, login, k8s, monkeypatch
) -> None:
    sent = _mock_twilio(monkeypatch)
    app = _app(gateway_app)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        h = await _setup_tenant(
            client,
            login,
            {"TWILIO_ACCOUNT_SID": "AC_PLATFORM_SID_LEARNED", "TWILIO_FROM_NUMBER": "+15550001111"},
        )
        resp = await client.post(
            "/v1/public/bot-a/dialout?namespace=tenant-a", json=DIAL, headers=h["operator_sk"]
        )
        assert resp.status_code == 400, resp.text
        assert "TWILIO_AUTH_TOKEN" in resp.text
        assert sent == []


async def test_operators_revoke_public_keys_but_not_private_keys(
    gateway_app, asgi_client, login, k8s
) -> None:
    """Revoking follows the creation rule: operators manage pk_ keys, admins manage sk_ keys."""
    app = _app(gateway_app)
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        h = await _setup_tenant(client, login, TENANT_TWILIO)
        admin = h["admin"]
        user = await client.post(
            "/v1/admin/users",
            json={
                "email": "op@a.test",
                "name": "Op",
                "password": "StrongOperatorPass123!",
                "role": "operator",
                "allowedNamespaces": ["tenant-a"],
            },
            headers=admin,
        )
        assert user.status_code == 200, user.text
        keys = (await client.get("/v1/api-keys?namespace=tenant-a", headers=admin)).json()
        by_name = {k["name"]: k["id"] for k in keys}
        client.cookies.clear()
        op = await login(client, "op@a.test", "StrongOperatorPass123!")

        denied = await client.delete(f"/v1/api-keys/{by_name['private-viewer']}", headers=op)
        assert denied.status_code == 403, denied.text
        assert "admin" in denied.text
        ok = await client.delete(f"/v1/api-keys/{by_name['public-operator']}", headers=op)
        assert ok.status_code == 200, ok.text
        client.cookies.clear()
        admin_ok = await client.delete(f"/v1/api-keys/{by_name['private-viewer']}", headers=admin)
        assert admin_ok.status_code == 200, admin_ok.text
