"""Login sessions: logout revokes the JWT, token types are not interchangeable, and
cookie-authenticated writes require a same-origin request."""

from __future__ import annotations

from pathlib import Path

from gateway_profiles import (
    HARDENED_ADMIN_EMAIL,
    HARDENED_ADMIN_PASSWORD,
    STATIC_KEY_SETTINGS,
    STATIC_SESSION_SECRET,
)
from pipecat_k8s_common.auth import mint_callback_token, mint_session_token, verify_session_token


# Combined security review 2026-11-24, finding L1.
async def test_logout_revokes_jwt(tmp_path: Path, gateway_app, asgi_client, login) -> None:
    app = gateway_app(**STATIC_KEY_SETTINGS)
    async with (
        app.router.lifespan_context(app),
        asgi_client(app, base_url="http://gateway.test") as c,
    ):
        hdr = await login(c, "admin@review.local", "Review-Admin-Password-1")
        assert (await c.get("/auth/me", headers=hdr)).status_code == 200
        assert (await c.post("/auth/logout", headers=hdr)).status_code == 200
        assert (await c.get("/auth/me", headers=hdr)).status_code == 401


# Combined security review 2026-11-24, finding L3.
def test_token_types_are_not_interchangeable() -> None:
    cb = mint_callback_token(STATIC_SESSION_SECRET, "sid-1", "pod-1")
    # A callback token is not a session token.
    assert verify_session_token(STATIC_SESSION_SECRET, cb) is None
    ws = mint_session_token(STATIC_SESSION_SECRET, "sid-1", "agent", namespace="ns")
    assert verify_session_token(STATIC_SESSION_SECRET, ws) is not None
    assert verify_session_token(STATIC_SESSION_SECRET, ws, expected_type="callback") is None


# Post-remediation review 2026-11-24, finding D2.
async def test_cookie_writes_require_same_origin(hardened_gateway, asgi_client, login) -> None:
    async with hardened_gateway() as (app, _store), asgi_client(app) as c:
        await login(c, HARDENED_ADMIN_EMAIL, HARDENED_ADMIN_PASSWORD)
        body = {"name": "csrf", "keyType": "private", "role": "system_admin"}
        for hdrs in (
            {"Sec-Fetch-Site": "same-site"},
            {"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"},
            {"Origin": "https://sibling.test"},
        ):
            r = await c.post("/v1/api-keys", json=body, headers=hdrs)
            assert r.status_code == 403, (hdrs, r.text)
        # Body-less POSTs are covered too.
        r = await c.post("/v1/sessions/nope/stop", headers={"Sec-Fetch-Site": "same-site"})
        assert r.status_code == 403

        # The dashboard itself, and non-browser clients, still work.
        assert (
            await c.post("/v1/api-keys", json=body, headers={"Sec-Fetch-Site": "same-origin"})
        ).status_code == 200
        assert (
            await c.post("/v1/api-keys", json=body, headers={"Origin": "http://test"})
        ).status_code == 200
        assert (await c.post("/v1/api-keys", json=body)).status_code == 200

        # JSON sent as text/plain (no preflight) is not parsed as JSON.
        import json as _json

        r = await c.post(
            "/v1/api-keys",
            content=_json.dumps(body),
            headers={"Content-Type": "text/plain", "Sec-Fetch-Site": "same-origin"},
        )
        assert r.status_code == 422

        # Bearer-authenticated calls are not subject to the cookie check.
        key = (await c.post("/v1/api-keys", json=body)).json()["key"]
        async with asgi_client(app) as bearer:
            r = await bearer.get(
                "/v1/agents",
                headers={"Authorization": f"Bearer {key}", "Sec-Fetch-Site": "cross-site"},
            )
            assert r.status_code == 200
