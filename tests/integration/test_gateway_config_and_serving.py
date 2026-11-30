"""Gateway startup and serving: configuration security checks, /readyz, Alembic migrations,
and dashboard SPA static-file serving."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from gateway_profiles import hardened_settings, static_key_settings
from pydantic import ValidationError
from sqlalchemy import inspect, text
from voiceplane_gateway.config import GatewaySettings
from voiceplane_gateway.db import SessionStore


# Combined security review 2026-11-24, finding C2, H3, H4.
def test_startup_configuration_checks() -> None:
    with pytest.raises(ValidationError):
        GatewaySettings(auth_mode="Enforced")  # H4: typo is rejected, never "dev mode"
    with pytest.raises(ValidationError):
        GatewaySettings(oauth2_default_role="system_admin")

    insecure = GatewaySettings(
        jwt_secret="dev-insecure-jwt-secret-change-in-prod",
        session_token_secret="short",
        internal_auth_secret="",
        livekit_api_key="devkey",
        livekit_api_secret="secret-dev-livekit-key-at-least-32-chars",
        admin_password="admin123",
    )
    problems = " | ".join(insecure.security_problems())
    for needle in (
        "VOICEPLANE_JWT_SECRET is a published default",
        "VOICEPLANE_SESSION_TOKEN_SECRET is shorter",
        "VOICEPLANE_INTERNAL_AUTH_SECRET is not set",
        "VOICEPLANE_LIVEKIT_API_KEY",
        "VOICEPLANE_ADMIN_PASSWORD",
    ):
        assert needle in problems
    with pytest.raises(RuntimeError):
        insecure.enforce_security()
    insecure.model_copy(update={"allow_insecure_defaults": True}).enforce_security()

    open_oauth = static_key_settings(oauth2_enabled=True, livekit_enabled=False)
    assert any("OAuth2" in p for p in open_oauth.security_problems())
    assert static_key_settings(livekit_enabled=False).security_problems() == []
    assert GatewaySettings().oauth2_default_role == "viewer"
    assert GatewaySettings().cookie_secure is True


# Post-remediation review 2026-11-24, finding E2.
def test_startup_check_rejects_weak_static_keys_and_optional_mode(tmp_path) -> None:
    strong = "k" * 40
    for overrides, needle in (
        ({"private_api_keys": "dev-token"}, "VOICEPLANE_PRIVATE_API_KEYS entry 1"),
        ({"public_api_keys": f"{strong},pk_dev_test"}, "VOICEPLANE_PUBLIC_API_KEYS entry 2"),
        ({"private_api_keys": "short-key"}, "shorter than"),
        ({"auth_mode": "optional"}, "VOICEPLANE_AUTH_MODE=optional"),
    ):
        problems = " | ".join(hardened_settings(tmp_path, **overrides).security_problems())
        assert needle in problems, (overrides, problems)
    ok = hardened_settings(tmp_path, private_api_keys=strong).security_problems()
    assert not [p for p in ok if "API_KEYS" in p]


async def test_gateway_readyz_reports_healthy_and_degraded(
    tmp_path: Path, gateway_app, asgi_client
) -> None:
    app = gateway_app(auth_mode="optional", dashboard_dist_dir=str(tmp_path / "no-dist"))
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        ok = await client.get("/readyz")
        assert ok.status_code == 200
        assert ok.json() == {
            "status": "ready",
            "checks": {"redis": "ok", "database": "ok", "podCache": "ok"},
            "activeWebsockets": 0,
        }

        # A shared-dependency outage is reported but keeps the replica in the Service (RES-2):
        # failing readiness here would take every replica out at the same moment.
        app.state.ctx.redis.ping = AsyncMock(side_effect=ConnectionError("redis down"))
        degraded = await client.get("/readyz")
        assert degraded.status_code == 200
        body = degraded.json()
        assert body["status"] == "degraded"
        assert body["checks"]["redis"].startswith("error:")
        assert body["checks"]["database"] == "ok"


async def test_alembic_fresh_db_migrates_to_head(tmp_path: Path) -> None:
    # 1. Fresh DB gets migrated and stamped at head
    fresh_url = f"sqlite+aiosqlite:///{tmp_path / 'fresh.db'}"
    store = SessionStore(fresh_url)
    await store.init_db()
    async with store.engine.connect() as conn:
        tables = await conn.run_sync(lambda c: set(inspect(c).get_table_names()))
        assert {
            "sessions",
            "session_recordings",
            "users",
            "api_keys",
            "audit_logs",
            "projects",
            "webhooks",
            "agent_revisions",
            "org_quotas",
            "scim_tokens",
            "session_events",
            "alembic_version",
        } <= tables
        rev = (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar_one()
        assert rev == "0011_scaling_indexes_concurrent"
    await store.close()


# Security remediation, finding C-1.
async def test_spa_path_traversal_blocked(tmp_path: Path, gateway_app, asgi_client) -> None:
    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    (dist_dir / "index.html").write_text("<html>SPA</html>", encoding="utf-8")
    (dist_dir / "app.js").write_text("console.log('ok')", encoding="utf-8")
    secret_file = tmp_path / "host-secret.txt"
    secret_file.write_text("SUPER_SECRET_TOKEN", encoding="utf-8")

    app = gateway_app(
        auth_mode="enforced",
        jwt_secret="c1-jwt-secret-32-chars-minimum-ok",
        dashboard_dist_dir=str(dist_dir),
    )
    async with app.router.lifespan_context(app), asgi_client(app) as client:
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


async def test_openapi_docs_gated_by_auth_mode_and_enable_docs(
    tmp_path: Path, gateway_app, asgi_client
) -> None:
    no_dist = str(tmp_path / "no-dist")
    cases = [
        ({"auth_mode": "enforced", "enable_docs": None}, 404),
        ({"auth_mode": "optional", "enable_docs": None}, 200),
        ({"auth_mode": "enforced", "enable_docs": True}, 200),
        ({"auth_mode": "optional", "enable_docs": False}, 404),
    ]
    for overrides, expected_status in cases:
        app = gateway_app(dashboard_dist_dir=no_dist, **overrides)
        async with app.router.lifespan_context(app), asgi_client(app) as client:
            assert (await client.get("/docs")).status_code == expected_status, overrides
            assert (await client.get("/redoc")).status_code == expected_status, overrides
            assert (await client.get("/openapi.json")).status_code == expected_status, overrides


async def test_agent_restart_honors_custom_note(tmp_path: Path, gateway_app, asgi_client) -> None:
    app = gateway_app(auth_mode="optional", dashboard_dist_dir=str(tmp_path / "no-dist"))
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        create = await client.post(
            "/v1/agents",
            json={
                "name": "restart-note-bot",
                "spec": {"image": "ghcr.io/acme/restart-note-bot:1.0.0"},
            },
        )
        assert create.status_code == 200

        custom_restart = await client.post(
            "/v1/agents/restart-note-bot/restart",
            json={"note": "Rotate STT credentials"},
        )
        assert custom_restart.status_code == 200

        default_restart = await client.post("/v1/agents/restart-note-bot/restart")
        assert default_restart.status_code == 200

        revs = (await client.get("/v1/agents/restart-note-bot/revisions")).json()
        notes = [r.get("note") for r in revs]
        assert "Rotate STT credentials" in notes
        assert "Manual rolling restart" in notes

        audits = (
            await client.get(
                "/v1/audit-logs",
                params={"action": "agent.restart", "limit": 10},
            )
        ).json()
        audit_notes = [a.get("details", {}).get("note") for a in audits]
        assert "Rotate STT credentials" in audit_notes
        assert "Manual rolling restart" in audit_notes
