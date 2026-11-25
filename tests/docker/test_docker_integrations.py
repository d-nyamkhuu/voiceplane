"""Opt-in integration tests against local Docker containers (PostgreSQL 16, Dex, Keycloak).

Run with:
    make test-docker
or:
    VOICEPLANE_DOCKER_TESTS=1 .venv/bin/pytest tests/docker -v -s
"""

from __future__ import annotations

import asyncio
import html
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import httpx
import pytest
from voiceplane_common.models import SessionEventInput
from voiceplane_gateway.db import SessionStore

pytestmark = [
    pytest.mark.docker,
    pytest.mark.skipif(
        os.environ.get("VOICEPLANE_DOCKER_TESTS") != "1" or shutil.which("docker") is None,
        reason="Set VOICEPLANE_DOCKER_TESTS=1 with Docker installed to run Docker tests",
    ),
]


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _docker_rm(name: str) -> None:
    subprocess.run(
        ["docker", "rm", "-f", name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


async def _wait_http_ok(url: str, *, timeout_s: float = 90.0) -> httpx.Response:
    deadline = time.monotonic() + timeout_s
    last_err: Exception | None = None
    async with httpx.AsyncClient(timeout=5.0) as client:
        while time.monotonic() < deadline:
            try:
                resp = await client.get(url)
                if resp.status_code < 500:
                    return resp
            except Exception as exc:
                last_err = exc
            await asyncio.sleep(1.0)
    raise TimeoutError(f"Service at {url} did not become ready in {timeout_s}s: {last_err}")


def _parse_html_form(page_html: str) -> tuple[str, dict[str, str]]:
    """Extract the first HTML <form> action (empty if omitted) and its <input> fields."""
    form_match = re.search(
        r"<form\b([^>]*)>(.*?)</form>",
        page_html,
        re.IGNORECASE | re.DOTALL,
    )
    assert form_match, f"No HTML form found in response:\n{page_html[:800]}"
    attrs, body = form_match.group(1), form_match.group(2)
    act_m = re.search(r'action=["\']([^"\']*)["\']', attrs, re.IGNORECASE)
    action = html.unescape(act_m.group(1)) if act_m else ""
    fields: dict[str, str] = {}
    for inp in re.finditer(r"<input\b[^>]*>", body, re.IGNORECASE):
        tag = inp.group(0)
        name_m = re.search(r'name=["\']([^"\']+)["\']', tag, re.IGNORECASE)
        if not name_m:
            continue
        val_m = re.search(r'value=["\']([^"\']*)["\']', tag, re.IGNORECASE)
        fields[html.unescape(name_m.group(1))] = html.unescape(val_m.group(1)) if val_m else ""
    return action, fields


# ---------------------------------------------------------------------------
# 1. PostgreSQL 16 (Alembic 0001..0005, advisory locks, SQL analytics, blobs)
# ---------------------------------------------------------------------------


async def test_docker_postgres_migrations_concurrency_and_analytics() -> None:
    pg_port = _free_port()
    cname = f"vp-it-pg-{pg_port}"
    _docker_rm(cname)
    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            cname,
            "-p",
            f"127.0.0.1:{pg_port}:5432",
            "-e",
            "POSTGRES_USER=voiceplane",
            "-e",
            "POSTGRES_PASSWORD=vpsecretpass",
            "-e",
            "POSTGRES_DB=voiceplane",
            "postgres:16-alpine",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    try:
        import asyncpg

        for _ in range(40):
            try:
                conn = await asyncpg.connect(
                    f"postgresql://voiceplane:vpsecretpass@127.0.0.1:{pg_port}/voiceplane",
                    timeout=2.0,
                )
                await conn.close()
                break
            except Exception:
                await asyncio.sleep(0.5)
        else:
            raise TimeoutError("PostgreSQL container did not accept TCP connections")

        db_url = f"postgresql+asyncpg://voiceplane:vpsecretpass@127.0.0.1:{pg_port}/voiceplane"
        stores = [SessionStore(db_url) for _ in range(4)]
        try:
            # 4 concurrent replicas running Alembic migrations + bootstrap admin simultaneously
            await asyncio.gather(*(s.init_db() for s in stores))
            await asyncio.gather(
                *(
                    s.ensure_bootstrap_admin("admin@voiceplane.local", "StrongAdminPassword123!")
                    for s in stores
                )
            )
            users = await stores[0].list_users()
            assert len(users) == 1 and users[0].email == "admin@voiceplane.local"

            store = stores[0]
            await store.create_project("acme", "acme-ns", "Docker Postgres test")
            await store.upsert_org_quota(
                "acme-ns",
                max_concurrent_sessions=10,
                max_monthly_minutes=500,
                max_monthly_sessions=100,
                max_agents=5,
            )
            await store.record_agent_revision(
                "acme-ns",
                "pg-bot",
                "rev0001",
                {"image": "img:v1"},
                bot_code="async def bot(a): pass",
                created_by="admin@voiceplane.local",
                note="pg-test",
            )

            for idx, (ttfb, ttfa, status) in enumerate(
                [
                    (100.0, 200.0, "completed"),
                    (150.0, 250.0, "completed"),
                    (200.0, 350.0, "completed"),
                    (400.0, 600.0, "error"),
                ]
            ):
                sid = f"pg-sess-{idx}"
                await store.create_session(
                    session_id=sid,
                    agent_name="pg-bot",
                    namespace="acme-ns",
                    pod_name=f"pg-pod-{idx}",
                    revision="rev0001",
                    transport="livekit",
                    metadata={
                        "claimType": "warm",
                        "runnerMetrics": {
                            "ttfbMs": ttfb,
                            "ttfaMs": ttfa,
                            "llmTokens": 120,
                            "ttsChars": 80,
                        },
                    },
                )
                await store.append_session_events(
                    sid,
                    [
                        SessionEventInput(
                            offsetMs=100,
                            category="transcript",
                            eventType="user.transcript",
                            actor="user",
                            title="User",
                            text="Hello PG",
                        )
                    ],
                )
                await store.complete_session(sid, status=status, exit_reason="done")

            await store.save_session_recording(
                session_id="pg-sess-0",
                namespace="acme-ns",
                agent_name="pg-bot",
                content_type="audio/wav",
                audio_bytes=b"RIFF\x24\x00\x00\x00WAVEfmt ",
                duration_ms=500,
            )
            rec = await store.get_session_recording("pg-sess-0", include_blob=True)
            assert rec is not None and rec.audio_blob is not None
            assert rec.audio_blob.startswith(b"RIFF")

            usage = await store.compute_org_usage("acme-ns", agent_count=1)
            assert usage.monthlySessions == 4 and usage.activeSessions == 0

            analytics = await store.compute_session_analytics(namespace="acme-ns")
            assert analytics.totalSessions == 4
            assert analytics.completedSessions == 3 and analytics.errorSessions == 1
            assert analytics.p50TtfbMs == 175.0 and analytics.p95TtfbMs == 370.0

            rm = (await store.compute_revision_metrics("acme-ns", "pg-bot", ["rev0001"]))["rev0001"]
            assert rm.totalSessions == 4 and rm.errorSessions == 1

            # Durable webhook queue: 4 concurrent replicas claiming with FOR UPDATE SKIP LOCKED
            # must partition 8 due deliveries with zero duplicates.
            hook = await store.create_webhook(
                name="pg-durable-hook",
                url="https://hooks.acme.example/pg",
                events=["*"],
                namespace="acme-ns",
            )
            enqueued = await store.enqueue_webhook_deliveries(
                [(hook.id, "session.completed", f'{{"idx":{i}}}') for i in range(8)]
            )
            assert len(enqueued) == 8
            batches = await asyncio.gather(
                *(s.claim_due_webhook_deliveries(limit=3, lease_seconds=60) for s in stores)
            )
            claimed_ids = [d.id for batch in batches for d, _ in batch]
            assert len(claimed_ids) == 8
            assert set(claimed_ids) == set(enqueued)
            # All 8 now hold active leases -> subsequent claim returns empty
            assert await store.claim_due_webhook_deliveries(limit=10, lease_seconds=60) == []
        finally:
            for s in stores:
                await s.close()
    finally:
        _docker_rm(cname)


# ---------------------------------------------------------------------------
# 2. Dex OIDC (real OIDC discovery, PKCE S256, code exchange, group mapping)
# ---------------------------------------------------------------------------


async def test_docker_dex_oidc_pkce_login_and_group_mapping(
    gateway_app, live_server
) -> None:
    dex_port = _free_port()
    gw_port = _free_port()
    cname = f"vp-it-dex-{dex_port}"
    _docker_rm(cname)

    # bcrypt hash for "password" (cost 10)
    pw_hash = "$2a$10$2b2cU8CPhOTaGrs1HRQuAueS7JTT5ZHsHSzYiFPm1leZck7Mc8T4W"
    dex_issuer = f"http://127.0.0.1:{dex_port}/dex"
    gw_base = f"http://127.0.0.1:{gw_port}"

    dex_cfg = f"""
issuer: {dex_issuer}
storage:
  type: memory
web:
  http: 0.0.0.0:5556
enablePasswordDB: true
staticPasswords:
  - email: "alice@acme.example"
    hash: "{pw_hash}"
    username: "Alice Admin"
    userID: "dex-user-alice"
staticClients:
  - id: voiceplane-dex
    redirectURIs:
      - "{gw_base}/auth/oauth2/callback"
    name: "Voiceplane"
    secret: "dex-client-secret-123"
"""
    tmpdir = Path(tempfile.mkdtemp(prefix="vp-dex-"))
    cfg_file = tmpdir / "dex.yaml"
    cfg_file.write_text(dex_cfg, encoding="utf-8")
    os.chmod(cfg_file, 0o644)

    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            cname,
            "-p",
            f"127.0.0.1:{dex_port}:5556",
            "-v",
            f"{cfg_file}:/etc/dex/config.yaml:ro",
            "ghcr.io/dexidp/dex:v2.41.1",
            "dex",
            "serve",
            "/etc/dex/config.yaml",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    try:
        disco = await _wait_http_ok(
            f"{dex_issuer}/.well-known/openid-configuration", timeout_s=45.0
        )
        assert disco.status_code == 200
        assert disco.json()["issuer"] == dex_issuer

        app = gateway_app(
            auth_mode="enforced",
            cookie_secure=False,
            jwt_secret="dex-jwt-secret-32-chars-minimum-ok!!",
            session_token_secret="dex-sess-secret-32-chars-minimum-ok!",
            internal_auth_secret="dex-internal-secret-32-chars-min-ok!",
            gateway_public_url=gw_base,
            allowed_internal_hosts="127.0.0.1,localhost",
            oauth2_enabled=True,
            oauth2_provider_name="Dex",
            oauth2_issuer_url=dex_issuer,
            oauth2_client_id="voiceplane-dex",
            oauth2_client_secret="dex-client-secret-123",
            oauth2_scopes="openid email profile",
            oauth2_default_role="viewer",
            oauth2_admin_emails="alice@acme.example",
            admin_email="admin@voiceplane.local",
            admin_password="StrongAdminPassword123!",
        )
        live_server(app, port=gw_port)
        async with httpx.AsyncClient(follow_redirects=False, timeout=15.0) as browser:
            # 1. Start OAuth2 PKCE login on Voiceplane
            r_login = await browser.get(f"{gw_base}/auth/oauth2/login")
            assert r_login.status_code == 302
            dex_auth_url = r_login.headers["location"]
            assert dex_auth_url.startswith(f"{dex_issuer}/auth")
            assert "code_challenge=" in dex_auth_url

            # 2. Follow Dex redirects to the local password login form
            cur = await browser.get(dex_auth_url, follow_redirects=True)
            assert cur.status_code == 200
            action, fields = _parse_html_form(cur.text)
            post_url = urllib.parse.urljoin(str(cur.url), action)
            fields["login"] = "alice@acme.example"
            fields["password"] = "password"

            # 3. Submit credentials to Dex (may land on approval page or redirect straight back)
            after_pw = await browser.post(post_url, data=fields, follow_redirects=False)
            hops = 0
            callback_url: str | None = None
            resp = after_pw
            while hops < 10:
                hops += 1
                if resp.status_code in (301, 302, 303, 307, 308):
                    loc = urllib.parse.urljoin(str(resp.url), resp.headers["location"])
                    if loc.startswith(f"{gw_base}/auth/oauth2/callback"):
                        callback_url = loc
                        break
                    resp = await browser.get(loc, follow_redirects=False)
                elif resp.status_code == 200 and "<form" in resp.text.lower():
                    # Dex approval screen
                    act2, f2 = _parse_html_form(resp.text)
                    f2["approval"] = "approve"
                    resp = await browser.post(
                        urllib.parse.urljoin(str(resp.url), act2),
                        data=f2,
                        follow_redirects=False,
                    )
                else:
                    raise AssertionError(
                        f"Unexpected Dex response {resp.status_code}: {resp.text[:500]}"
                    )

            assert callback_url is not None, "Dex never redirected to Voiceplane callback"

            # 4. Complete callback on Voiceplane (validates CSRF cookie + PKCE + userinfo)
            r_cb = await browser.get(callback_url, follow_redirects=False)
            assert r_cb.status_code == 302, r_cb.text
            assert r_cb.headers["location"] == "/"

            # 5. Session cookie authenticates /auth/me as Dex-provisioned user
            me = await browser.get(f"{gw_base}/auth/me")
            assert me.status_code == 200, me.text
            user = me.json()["user"]
            assert user["email"] == "alice@acme.example"
            assert user["authProvider"] == "oauth2"
            assert user["role"] == "system_admin"
    finally:
        _docker_rm(cname)
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# 3. Keycloak 26 SAML 2.0 (real RSA-SHA256 XMLDSig verified by signxml + replay)
# ---------------------------------------------------------------------------


async def test_docker_keycloak_saml2_signed_login_and_replay_protection(
    gateway_app, live_server
) -> None:
    kc_port = _free_port()
    gw_port = _free_port()
    cname = f"vp-it-kc-{kc_port}"
    _docker_rm(cname)

    gw_base = f"http://127.0.0.1:{gw_port}"
    sp_entity_id = f"{gw_base}/auth/saml/metadata"
    acs_url = f"{gw_base}/auth/saml/acs"

    realm_export: dict[str, Any] = {
        "realm": "voiceplane",
        "enabled": True,
        "sslRequired": "none",
        "groups": [{"name": "voice-operators"}],
        "users": [
            {
                "username": "saml-alice",
                "email": "saml-alice@acme.example",
                "firstName": "Alice",
                "lastName": "Saml",
                "enabled": True,
                "emailVerified": True,
                "credentials": [
                    {"type": "password", "value": "SamlPass123!", "temporary": False}
                ],
                "groups": ["/voice-operators"],
            }
        ],
        "clients": [
            {
                "clientId": sp_entity_id,
                "name": "Voiceplane SP",
                "protocol": "saml",
                "enabled": True,
                "frontchannelLogout": False,
                "redirectUris": [f"{gw_base}/*"],
                "adminUrl": acs_url,
                "attributes": {
                    "saml.authnstatement": "true",
                    "saml.server.signature": "true",
                    "saml.assertion.signature": "true",
                    "saml.signature.algorithm": "RSA_SHA256",
                    "saml.client.signature": "false",
                    "saml.force.post.binding": "true",
                    "saml_force_name_id_format": "true",
                    "saml_name_id_format": "email",
                    "saml_assertion_consumer_url_post": acs_url,
                },
                "protocolMappers": [
                    {
                        "name": "email",
                        "protocol": "saml",
                        "protocolMapper": "saml-user-property-mapper",
                        "config": {
                            "user.attribute": "email",
                            "friendly.name": "email",
                            "attribute.name": "email",
                            "attribute.nameformat": "Basic",
                        },
                    },
                    {
                        "name": "groups",
                        "protocol": "saml",
                        "protocolMapper": "saml-group-membership-mapper",
                        "config": {
                            "attribute.name": "groups",
                            "attribute.nameformat": "Basic",
                            "single": "true",
                            "full.path": "false",
                        },
                    },
                ],
            }
        ],
    }

    tmpdir = Path(tempfile.mkdtemp(prefix="vp-kc-"))
    realm_file = tmpdir / "voiceplane-realm.json"
    realm_file.write_text(json.dumps(realm_export), encoding="utf-8")
    os.chmod(realm_file, 0o644)

    subprocess.run(
        [
            "docker",
            "run",
            "-d",
            "--name",
            cname,
            "-p",
            f"127.0.0.1:{kc_port}:8080",
            "-e",
            "KC_BOOTSTRAP_ADMIN_USERNAME=admin",
            "-e",
            "KC_BOOTSTRAP_ADMIN_PASSWORD=admin",
            "-v",
            f"{realm_file}:/opt/keycloak/data/import/voiceplane-realm.json:ro",
            "quay.io/keycloak/keycloak:26.0",
            "start-dev",
            "--import-realm",
        ],
        check=True,
        stdout=subprocess.DEVNULL,
    )
    try:
        descriptor_url = f"http://127.0.0.1:{kc_port}/realms/voiceplane/protocol/saml/descriptor"
        desc_resp = await _wait_http_ok(descriptor_url, timeout_s=120.0)
        assert desc_resp.status_code == 200, desc_resp.text

        # Parse real Keycloak SAML IdP metadata XML for entityID, SSO URL, and X.509 signing cert
        root = ET.fromstring(desc_resp.text)
        ns = {
            "md": "urn:oasis:names:tc:SAML:2.0:metadata",
            "ds": "http://www.w3.org/2000/09/xmldsig#",
        }
        idp_entity_id = root.attrib["entityID"]
        cert_el = root.find(".//md:KeyDescriptor[@use='signing']//ds:X509Certificate", ns)
        if cert_el is None:
            cert_el = root.find(".//ds:X509Certificate", ns)
        assert cert_el is not None and cert_el.text
        idp_cert = cert_el.text.strip()
        sso_el = root.find(
            ".//md:SingleSignOnService[@Binding='urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect']",
            ns,
        )
        assert sso_el is not None
        idp_sso_url = sso_el.attrib["Location"]

        app = gateway_app(
            auth_mode="enforced",
            cookie_secure=False,
            jwt_secret="kc-jwt-secret-32-chars-minimum-ok!!!",
            session_token_secret="kc-sess-secret-32-chars-minimum-ok!!",
            internal_auth_secret="kc-internal-secret-32-chars-min-ok!!",
            gateway_public_url=gw_base,
            saml_enabled=True,
            saml_provider_name="Keycloak",
            saml_idp_entity_id=idp_entity_id,
            saml_idp_sso_url=idp_sso_url,
            saml_idp_x509_cert=idp_cert,
            saml_default_role="viewer",
            saml_group_role_map_json='{"voice-operators":"operator"}',
            saml_group_namespace_map_json='{"voice-operators":["voiceplane-agents"]}',
            admin_email="admin@voiceplane.local",
            admin_password="StrongAdminPassword123!",
        )

        live_server(app, port=gw_port)
        async with httpx.AsyncClient(follow_redirects=False, timeout=20.0) as browser:
            # 1. SP-initiated SAML login sets browser-bound voiceplane_saml_req cookie
            r_login = await browser.get(f"{gw_base}/auth/saml/login?relay_state=/sessions")
            assert r_login.status_code == 302
            kc_redirect = r_login.headers["location"]
            assert "SAMLRequest=" in kc_redirect

            # 2. Load Keycloak login form
            kc_page = await browser.get(kc_redirect, follow_redirects=True)
            assert kc_page.status_code == 200
            form_action, form_fields = _parse_html_form(kc_page.text)
            form_fields["username"] = "saml-alice"
            form_fields["password"] = "SamlPass123!"

            # httpx skips Secure cookies on http://127.0.0.1 (browsers treat loopback as secure)
            cookie_hdrs = [
                c.split(";", 1)[0]
                for resp_step in [*kc_page.history, kc_page]
                for c in resp_step.headers.get_list("set-cookie")
            ]
            extra_headers = {"Cookie": "; ".join(cookie_hdrs)} if cookie_hdrs else {}

            # 3. Submit credentials -> Keycloak auto-POST form with RSA-SHA256 SAMLResponse
            kc_post = await browser.post(
                urllib.parse.urljoin(str(kc_page.url), form_action),
                data=form_fields,
                headers=extra_headers,
                follow_redirects=True,
            )
            body_only = re.sub(
                r"<(head|script|style)[^>]*>.*?</\1>", "", kc_post.text, flags=re.I | re.S
            )
            assert kc_post.status_code == 200, (
                f"Keycloak {kc_post.status_code} (cookies={len(cookie_hdrs)}): "
                + re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", body_only))[:600]
            )
            acs_action, acs_fields = _parse_html_form(kc_post.text)
            assert acs_action == acs_url, f"Expected ACS {acs_url}, got {acs_action}"
            assert "SAMLResponse" in acs_fields

            # 4. POST Keycloak's real signed SAMLResponse to Voiceplane /auth/saml/acs
            r_acs = await browser.post(acs_url, data=acs_fields, follow_redirects=False)
            assert r_acs.status_code == 302, f"ACS rejected Keycloak SAMLResponse: {r_acs.text}"
            assert r_acs.headers["location"] == "/sessions"

            # 5. Verify authenticated session & group-to-role mapping
            me = await browser.get(f"{gw_base}/auth/me")
            assert me.status_code == 200, me.text
            user = me.json()["user"]
            assert user["email"] == "saml-alice@acme.example"
            assert user["authProvider"] == "saml"
            assert user["role"] == "operator"
            assert user["allowedNamespaces"] == ["voiceplane-agents"]

            # 6. Replaying the exact same Keycloak SAMLResponse must be rejected (401/400)
            r_replay = await browser.post(acs_url, data=acs_fields, follow_redirects=False)
            assert r_replay.status_code in (400, 401), r_replay.text
    finally:
        _docker_rm(cname)
        shutil.rmtree(tmpdir, ignore_errors=True)
