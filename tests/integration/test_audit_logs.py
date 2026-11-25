"""Audit log: login, failed-login and API-key events, login rate limiting, CSV/JSON export
(with spreadsheet-formula neutralisation), and unsigned internal callbacks."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pipecat_k8s_common.auth import sign_internal_request
from pipecat_k8s_gateway.routes.audit import _csv_safe


@pytest.fixture
def gateway_settings(tmp_path) -> dict[str, Any]:
    return dict(
        auth_mode="enforced",
        jwt_secret="tier1-jwt-secret-key-32-chars-min",
        internal_auth_secret="tier1-internal-hmac-secret",
        admin_email="admin@tier1.local",
        admin_password="password123",
        rate_limit_login_rpm=3,
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )


async def test_audit_logs_rate_limiting_and_internal_hmac(client, admin_headers) -> None:
    # 1. Login succeeds and writes audit event (the admin_headers fixture logs in)
    admin_hdr = admin_headers

    # 2. Failed logins trigger audit logs AND rate limiting (limit=3/min)
    assert (
        await client.post("/auth/login", json={"email": "admin@tier1.local", "password": "wrong"})
    ).status_code == 401
    assert (
        await client.post("/auth/login", json={"email": "admin@tier1.local", "password": "wrong"})
    ).status_code == 401
    # 4th login attempt within 1 minute hits Redis 429 rate limit!
    rl = await client.post("/auth/login", json={"email": "admin@tier1.local", "password": "wrong"})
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


# Combined security review 2026-11-24, finding M10.
def test_csv_cells_are_neutralised() -> None:
    assert _csv_safe('=HYPERLINK("http://x")') == "'=HYPERLINK(\"http://x\")"
    assert _csv_safe("+1") == "'+1"
    assert _csv_safe("@SUM(A1)") == "'@SUM(A1)"
    assert _csv_safe("user@example.com") == "user@example.com"
