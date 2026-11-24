"""Regression tests for security-review-2026-11-24-post-remediation.md (High and Medium items)."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

import fakeredis.aioredis
import httpx
import pytest
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.main import create_gateway_app
from test_enterprise_revisions_quotas_saml_scim import _EnterpriseFakeK8s

ADMIN_EMAIL = "admin@corp.example"
ADMIN_PASSWORD = "SuperSecureAdminPassword123!"
TELEPHONY_SECRET = "telephony-shared-secret-32-characters-long!!"


class _SecretTypedK8s(_EnterpriseFakeK8s):
    """Fake cluster whose tenant namespace holds a registry pull Secret and a TLS Secret."""

    async def get_secret_type(self, name: str, namespace: str) -> str | None:
        return {
            "registry-creds": "kubernetes.io/dockerconfigjson",
            "tls-cert": "kubernetes.io/tls",
        }.get(name, "Opaque")


def _settings(tmp_path: Any, **overrides: Any) -> GatewaySettings:
    base: dict[str, Any] = dict(
        auth_mode="enforced",
        gateway_public_url="http://test",
        jwt_secret="probe-jwt-secret-32-characters-minimum!",
        session_token_secret="probe-sess-secret-32-characters-min!!",
        internal_auth_secret="probe-int-secret-32-characters-min!!!",
        livekit_api_key="lk-key-probe",
        livekit_api_secret="probe-lk-secret-32-characters-minimum!",
        admin_email=ADMIN_EMAIL,
        admin_password=ADMIN_PASSWORD,
        cookie_secure=False,
        scim_enabled=True,
        telephony_auth_secret=TELEPHONY_SECRET,
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    base.update(overrides)
    return GatewaySettings(**base)


@contextlib.asynccontextmanager
async def _gateway(tmp_path: Any, k8s: Any = None, **overrides: Any) -> AsyncIterator[Any]:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'gw.db'}")
    app = create_gateway_app(
        settings=_settings(tmp_path, **overrides),
        redis_client=redis,
        k8s_client=k8s or _SecretTypedK8s(),
        session_store=store,
    )
    async with app.router.lifespan_context(app):
        yield app, store


def _client(app: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _login(client: httpx.AsyncClient, email: str, password: str) -> None:
    r = await client.post("/auth/login", json={"email": email, "password": password})
    assert r.status_code == 200, r.text


async def _scim_headers(admin: httpx.AsyncClient) -> dict[str, str]:
    r = await admin.post("/v1/admin/scim-tokens", json={"name": "idp"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


# ---------- A1: strict SCIM boolean parsing ----------


@pytest.mark.asyncio
async def test_a1_scim_entra_string_false_deactivates(tmp_path) -> None:
    async with _gateway(tmp_path) as (app, _store), _client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        scim = await _scim_headers(admin)
        r = await admin.post(
            "/v1/admin/users",
            json={
                "email": "bob@corp.example",
                "name": "Bob",
                "password": "BobPassword-123456!",
                "role": "operator",
                "allowedNamespaces": ["pipecat-agents"],
            },
        )
        bob_id = r.json()["id"]
        async with _client(app) as bob:
            await _login(bob, "bob@corp.example", "BobPassword-123456!")
            # The exact disable-user payload Entra ID sends for non-gallery apps.
            r = await admin.patch(
                f"/scim/v2/Users/{bob_id}",
                headers=scim,
                json={
                    "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                    "Operations": [{"op": "Replace", "path": "active", "value": "False"}],
                },
            )
            assert r.status_code == 200, r.text
            assert r.json()["active"] is False
            assert (await bob.get("/auth/me")).status_code == 401

        # Path-less form with a string value, then re-activation with "True".
        r = await admin.patch(
            f"/scim/v2/Users/{bob_id}",
            headers=scim,
            json={"Operations": [{"op": "replace", "value": {"active": "True"}}]},
        )
        assert r.status_code == 200 and r.json()["active"] is True
        r = await admin.put(
            f"/scim/v2/Users/{bob_id}",
            headers=scim,
            json={"userName": "bob@corp.example", "active": "false"},
        )
        assert r.status_code == 200 and r.json()["active"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["no", "0", 0, 1, None, "", "yes", {"x": 1}])
async def test_a1_scim_rejects_ambiguous_active(tmp_path, bad) -> None:
    async with _gateway(tmp_path) as (app, _store), _client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        scim = await _scim_headers(admin)
        r = await admin.post(
            "/scim/v2/Users", headers=scim, json={"userName": "c@corp.example", "active": True}
        )
        assert r.status_code == 201, r.text
        uid = r.json()["id"]
        r = await admin.patch(
            f"/scim/v2/Users/{uid}",
            headers=scim,
            json={"Operations": [{"op": "replace", "path": "active", "value": bad}]},
        )
        assert r.status_code == 400, r.text
        assert r.json()["scimType"] == "invalidValue"
        r = await admin.post(
            "/scim/v2/Users", headers=scim, json={"userName": "d@corp.example", "active": bad}
        )
        assert r.status_code == 400


# ---------- A2: API keys follow their owner ----------


@pytest.mark.asyncio
async def test_a2_deactivate_and_delete_revoke_owned_keys(tmp_path) -> None:
    async with _gateway(tmp_path) as (app, store), _client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        scim = await _scim_headers(admin)
        r = await admin.post(
            "/v1/admin/users",
            json={
                "email": "bob@corp.example",
                "name": "Bob",
                "password": "BobPassword-123456!",
                "role": "admin",
                "allowedNamespaces": ["pipecat-agents"],
            },
        )
        bob_id = r.json()["id"]
        async with _client(app) as bob:
            await _login(bob, "bob@corp.example", "BobPassword-123456!")
            r = await bob.post(
                "/v1/api-keys", json={"name": "ci", "keyType": "private", "role": "operator"}
            )
            assert r.status_code == 200, r.text
            assert r.json()["ownerUserId"] == bob_id
            key = r.json()["key"]
            # A key minted with Bob's key is still Bob's.
            r = await bob.post(
                "/v1/api-keys",
                json={"name": "child", "keyType": "public", "role": "operator"},
                headers={"Authorization": f"Bearer {key}"},
            )
            assert r.status_code == 200, r.text
            child = r.json()
            assert child["ownerUserId"] == bob_id

        kh = {"Authorization": f"Bearer {key}"}
        async with _client(app) as anon:
            assert (await anon.get("/v1/agents", headers=kh)).status_code == 200

            r = await admin.patch(
                f"/scim/v2/Users/{bob_id}",
                headers=scim,
                json={"Operations": [{"op": "replace", "path": "active", "value": False}]},
            )
            assert r.status_code == 200
            assert (await anon.get("/v1/agents", headers=kh)).status_code == 401
            assert (await store.get_api_key(child["id"])).isRevoked

            # Re-activation does not resurrect revoked keys.
            await admin.patch(
                f"/scim/v2/Users/{bob_id}",
                headers=scim,
                json={"Operations": [{"op": "replace", "path": "active", "value": True}]},
            )
            assert (await anon.get("/v1/agents", headers=kh)).status_code == 401


@pytest.mark.asyncio
async def test_a2_role_reduction_revokes_keys_and_delete_rejects(tmp_path) -> None:
    async with _gateway(tmp_path) as (app, store), _client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        r = await admin.post(
            "/v1/admin/users",
            json={
                "email": "eve@corp.example",
                "name": "Eve",
                "password": "EvePassword-123456!",
                "role": "admin",
                "allowedNamespaces": ["pipecat-agents"],
            },
        )
        eve_id = r.json()["id"]
        async with _client(app) as eve:
            await _login(eve, "eve@corp.example", "EvePassword-123456!")
            admin_key = (
                await eve.post(
                    "/v1/api-keys", json={"name": "a", "keyType": "private", "role": "admin"}
                )
            ).json()
            viewer_key = (
                await eve.post(
                    "/v1/api-keys", json={"name": "v", "keyType": "private", "role": "viewer"}
                )
            ).json()

        # Demote Eve to operator: the admin-role key exceeds her now and is revoked.
        r = await admin.patch(f"/v1/admin/users/{eve_id}", json={"role": "operator"})
        assert r.status_code == 200
        assert (await store.get_api_key(admin_key["id"])).isRevoked
        assert not (await store.get_api_key(viewer_key["id"])).isRevoked

        # Deleting the user revokes the rest.
        assert (await admin.delete(f"/v1/admin/users/{eve_id}")).status_code == 200
        assert (await store.get_api_key(viewer_key["id"])).isRevoked
        async with _client(app) as anon:
            r = await anon.get(
                "/v1/agents", headers={"Authorization": f"Bearer {viewer_key['key']}"}
            )
            assert r.status_code == 401


@pytest.mark.asyncio
async def test_a2_verify_rejects_key_whose_owner_lost_access_out_of_band(tmp_path) -> None:
    """Paths that bypass update_user (e.g. SAML/OAuth role sync) are caught at verification."""
    async with _gateway(tmp_path) as (_app, store):
        user = await store.create_user(
            email="sam@corp.example",
            name="Sam",
            role="admin",
            password="SamPassword-123456!",
            allowed_namespaces=["pipecat-agents"],
        )
        key = await store.create_api_key(
            name="k",
            key_type="private",
            role="admin",
            allowed_namespaces=["pipecat-agents"],
            owner_user_id=user.id,
        )
        assert await store.verify_api_key(key.key, ("private",)) is not None
        async with store.session_factory() as db:
            from pipecat_k8s_gateway.db import UserRow

            row = await db.get(UserRow, user.id)
            row.role = "viewer"
            await db.commit()
        assert await store.verify_api_key(key.key, ("private",)) is None
        with pytest.raises(ValueError):
            await store.create_api_key(
                name="too-big",
                key_type="private",
                role="admin",
                allowed_namespaces=["pipecat-agents"],
                owner_user_id=user.id,
            )


# ---------- D1: no local passwords on SSO accounts ----------


@pytest.mark.asyncio
async def test_d1_admin_cannot_set_password_on_sso_account(tmp_path) -> None:
    async with _gateway(tmp_path) as (app, store), _client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        await admin.post(
            "/v1/admin/users",
            json={
                "email": "ta@corp.example",
                "name": "TA",
                "password": "TenantAdmin-123456!",
                "role": "admin",
                "allowedNamespaces": ["pipecat-agents"],
            },
        )
        sso = await store.upsert_saml_user(
            email="sso@corp.example",
            name="SSO",
            subject="nameid-1",
            default_role="operator",
            default_namespace="pipecat-agents",
        )
        async with _client(app) as ta:
            await _login(ta, "ta@corp.example", "TenantAdmin-123456!")
            r = await ta.patch(
                f"/v1/admin/users/{sso.id}", json={"password": "Chosen-By-Tenant-Admin-1!"}
            )
            assert r.status_code == 400, r.text
            # Other edits still work.
            r = await ta.patch(f"/v1/admin/users/{sso.id}", json={"name": "Renamed"})
            assert r.status_code == 200

        # Even a hash written directly to the row does not enable password login.
        await store.update_user(sso.id, password="Written-Directly-123!")
        async with _client(app) as x:
            r = await x.post(
                "/auth/login",
                json={"email": "sso@corp.example", "password": "Written-Directly-123!"},
            )
            assert r.status_code == 401


# ---------- A3 / A4: SAML verifier and browser binding ----------

import base64  # noqa: E402
import datetime as dt  # noqa: E402
import hashlib  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402
from fastapi import HTTPException  # noqa: E402
from lxml import etree as LET  # noqa: E402
from pipecat_k8s_gateway import saml  # noqa: E402
from signxml import XMLSigner, methods  # noqa: E402

_DS = "http://www.w3.org/2000/09/xmldsig#"
_EXC = "http://www.w3.org/2001/10/xml-exc-c14n#"
_IDP = "https://idp.example/"


def _idp_keypair() -> tuple[rsa.RSAPrivateKey, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1)
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return key, cert.public_bytes(serialization.Encoding.PEM).decode()


def _saml_ctx(cert_pem: str, **overrides: Any) -> Any:
    values: dict[str, Any] = dict(
        saml_enabled=True,
        saml_idp_entity_id=_IDP,
        saml_idp_sso_url="https://idp.example/sso",
        saml_idp_x509_cert=cert_pem,
        saml_allowed_domains="example.com",
        gateway_public_url="https://gw.example",
    )
    values.update(overrides)
    cfg = GatewaySettings(**values)
    return SimpleNamespace(settings=cfg, redis=fakeredis.aioredis.FakeRedis(decode_responses=True))


async def _outstanding(ctx: Any, req_id: str) -> None:
    await ctx.redis.set(saml._saml_req_key(req_id), "1", ex=600)


def _handwritten_exc_c14n_response(
    ctx: Any, key: rsa.RSAPrivateKey, pfx: str, dsp: str, req_id: str, *, sha1: bool = False
) -> bytes:
    """Exclusive-C14N octets written out by hand, signed the way Okta/Keycloak sign them."""
    cfg = ctx.settings
    exp = (dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    acs, aud = cfg.resolved_saml_acs_url(), cfg.resolved_saml_sp_entity_id()
    issuer = f"<{pfx}:Issuer>{_IDP}</{pfx}:Issuer>"
    rest = (
        f"<{pfx}:Subject><{pfx}:NameID>alice@example.com</{pfx}:NameID>"
        f'<{pfx}:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<{pfx}:SubjectConfirmationData InResponseTo="{req_id}" NotOnOrAfter="{exp}" '
        f'Recipient="{acs}"></{pfx}:SubjectConfirmationData></{pfx}:SubjectConfirmation>'
        f"</{pfx}:Subject>"
        f'<{pfx}:Conditions NotOnOrAfter="{exp}"><{pfx}:AudienceRestriction>'
        f"<{pfx}:Audience>{aud}</{pfx}:Audience></{pfx}:AudienceRestriction></{pfx}:Conditions>"
    )
    open_tag = f'<{pfx}:Assertion xmlns:{pfx}="{saml.NS_SAML}" ID="_a{pfx}" Version="2.0">'
    canon = (open_tag + issuer + rest + f"</{pfx}:Assertion>").encode()
    digest = base64.b64encode((hashlib.sha1 if sha1 else hashlib.sha256)(canon).digest()).decode()
    sig_uri = (
        f"{_DS}rsa-sha1" if sha1 else "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
    )
    digest_uri = f"{_DS}sha1" if sha1 else "http://www.w3.org/2001/04/xmlenc#sha256"

    def signed_info(decl: str) -> str:
        return (
            f'<{dsp}:SignedInfo{decl}><{dsp}:CanonicalizationMethod Algorithm="{_EXC}">'
            f"</{dsp}:CanonicalizationMethod><{dsp}:SignatureMethod "
            f'Algorithm="{sig_uri}"></{dsp}:SignatureMethod>'
            f'<{dsp}:Reference URI="#_a{pfx}"><{dsp}:Transforms><{dsp}:Transform '
            f'Algorithm="{_DS}enveloped-signature"></{dsp}:Transform><{dsp}:Transform '
            f'Algorithm="{_EXC}"></{dsp}:Transform></{dsp}:Transforms><{dsp}:DigestMethod '
            f'Algorithm="{digest_uri}"></{dsp}:DigestMethod>'
            f"<{dsp}:DigestValue>{digest}</{dsp}:DigestValue></{dsp}:Reference></{dsp}:SignedInfo>"
        )

    sig_value = base64.b64encode(
        key.sign(
            signed_info(f' xmlns:{dsp}="{_DS}"').encode(),
            padding.PKCS1v15(),
            hashes.SHA1() if sha1 else hashes.SHA256(),
        )
    ).decode()
    signature = (
        f'<{dsp}:Signature xmlns:{dsp}="{_DS}">{signed_info("")}'
        f"<{dsp}:SignatureValue>{sig_value}</{dsp}:SignatureValue></{dsp}:Signature>"
    )
    return (
        f'<samlp:Response xmlns:samlp="{saml.NS_SAMLP}" ID="_r" Version="2.0" '
        f'Destination="{acs}" InResponseTo="{req_id}"><samlp:Status><samlp:StatusCode '
        'Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>'
        + open_tag
        + issuer
        + signature
        + rest
        + f"</{pfx}:Assertion></samlp:Response>"
    ).encode()


def _signxml_response(
    ctx: Any,
    key: rsa.RSAPrivateKey,
    cert_pem: str,
    *,
    req_id: str | None,
    nameid_xml: str = "alice@example.com",
    assertion_id: str = "_a1",
) -> bytes:
    cfg = ctx.settings
    exp = (dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    acs, aud = cfg.resolved_saml_acs_url(), cfg.resolved_saml_sp_entity_id()
    irt = f' InResponseTo="{req_id}"' if req_id else ""
    assertion = LET.fromstring(
        f'<saml2:Assertion xmlns:saml2="{saml.NS_SAML}" ID="{assertion_id}" Version="2.0">'
        f"<saml2:Issuer>{_IDP}</saml2:Issuer><saml2:Subject><saml2:NameID>{nameid_xml}"
        "</saml2:NameID><saml2:SubjectConfirmation "
        'Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
        f'<saml2:SubjectConfirmationData{irt} NotOnOrAfter="{exp}" Recipient="{acs}"/>'
        "</saml2:SubjectConfirmation></saml2:Subject>"
        f'<saml2:Conditions NotOnOrAfter="{exp}"><saml2:AudienceRestriction>'
        f"<saml2:Audience>{aud}</saml2:Audience></saml2:AudienceRestriction></saml2:Conditions>"
        "</saml2:Assertion>"
    )
    signed = XMLSigner(
        method=methods.enveloped,
        c14n_algorithm=_EXC,
    ).sign(assertion, key=key, cert=cert_pem, reference_uri=assertion_id)
    resp = LET.fromstring(
        f'<saml2p:Response xmlns:saml2p="{saml.NS_SAMLP}" ID="_r" Version="2.0"{irt}>'
        '<saml2p:Status><saml2p:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/>'
        "</saml2p:Status></saml2p:Response>"
    )
    resp.append(signed)
    return LET.tostring(resp)


def _b64(xml: bytes) -> str:
    return base64.b64encode(xml).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize("pfx,dsp", [("saml2", "ds"), ("saml", "dsig")])
async def test_a4_accepts_spec_conformant_exc_c14n_signatures(pfx, dsp) -> None:
    key, pem = _idp_keypair()
    ctx = _saml_ctx(pem)
    await _outstanding(ctx, "_req1")
    xml = _handwritten_exc_c14n_response(ctx, key, pfx, dsp, "_req1")
    result = await saml.validate_saml_response(ctx, _b64(xml), bound_request_id="_req1")
    assert result.email == "alice@example.com"


@pytest.mark.asyncio
async def test_a4_rejects_sha1_and_wrong_key() -> None:
    key, pem = _idp_keypair()
    rogue, rogue_pem = _idp_keypair()
    ctx = _saml_ctx(pem)
    await _outstanding(ctx, "_req")
    # Control: the SHA-256 form of the hand-written fixture verifies (see the test above).
    for xml in (
        _handwritten_exc_c14n_response(ctx, key, "saml2", "ds", "_req", sha1=True),
        _signxml_response(ctx, rogue, rogue_pem, req_id="_req"),
    ):
        with pytest.raises(HTTPException) as exc:
            await saml.validate_saml_response(ctx, _b64(xml), bound_request_id="_req")
        assert exc.value.status_code == 401
    # The request ID was never consumed by a rejected response.
    ok = _signxml_response(ctx, key, pem, req_id="_req")
    assert (await saml.validate_saml_response(ctx, _b64(ok), bound_request_id="_req")).email


@pytest.mark.asyncio
async def test_a4_utf16_doctype_rejected_before_parsing() -> None:
    _key, pem = _idp_keypair()
    ctx = _saml_ctx(pem)
    doc = (
        '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE r [<!ENTITY a "AAAA">]><r>&a;</r>'
    ).encode("utf-16")
    with pytest.raises(HTTPException) as exc:
        await saml.validate_saml_response(ctx, _b64(doc))
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_a4_comment_cannot_truncate_nameid() -> None:
    key, pem = _idp_keypair()
    ctx = _saml_ctx(pem, saml_allowed_domains="", saml_allow_open_registration=True)
    await _outstanding(ctx, "_req")
    xml = _signxml_response(
        ctx, key, pem, req_id="_req", nameid_xml="admin@example.com<!-- x -->.evil.org"
    )
    result = await saml.validate_saml_response(ctx, _b64(xml), bound_request_id="_req")
    assert result.subject == "admin@example.com.evil.org"


@pytest.mark.asyncio
async def test_a4_signature_wrapping_reads_only_the_signed_assertion() -> None:
    key, pem = _idp_keypair()
    ctx = _saml_ctx(pem)
    await _outstanding(ctx, "_req")
    good = LET.fromstring(_signxml_response(ctx, key, pem, req_id="_req"))
    signed = good.find(f"{{{saml.NS_SAML}}}Assertion")
    # Classic XSW: hide the signed assertion in an extension, put an evil copy (carrying the
    # original signature) where the SP looks.
    evil = LET.fromstring(LET.tostring(signed))
    evil.set("ID", "_evil")
    evil.find(f"{{{saml.NS_SAML}}}Subject/{{{saml.NS_SAML}}}NameID").text = "mallory@example.com"
    good.remove(signed)
    ext = LET.SubElement(good, f"{{{saml.NS_SAMLP}}}Extensions")
    ext.append(signed)
    good.append(evil)
    try:
        result = await saml.validate_saml_response(
            ctx, _b64(LET.tostring(good)), bound_request_id="_req"
        )
    except HTTPException as exc:
        assert exc.status_code == 401
    else:
        assert result.subject == "alice@example.com"


@pytest.mark.asyncio
async def test_a3_unsolicited_and_unbound_responses_rejected() -> None:
    key, pem = _idp_keypair()
    ctx = _saml_ctx(pem)
    # Unsolicited (no InResponseTo) is refused by default ...
    with pytest.raises(HTTPException) as exc:
        await saml.validate_saml_response(ctx, _b64(_signxml_response(ctx, key, pem, req_id=None)))
    assert exc.value.status_code == 401
    # ... and accepted only with the explicit opt-in.
    ctx_idp = _saml_ctx(pem, saml_allow_idp_initiated=True)
    xml = _signxml_response(ctx_idp, key, pem, req_id=None, assertion_id="_a2")
    assert (await saml.validate_saml_response(ctx_idp, _b64(xml))).email

    # A real, outstanding request ID that this browser did not start (login CSRF).
    await _outstanding(ctx, "_attacker_req")
    xml = _signxml_response(ctx, key, pem, req_id="_attacker_req", assertion_id="_a3")
    for cookie in (None, "_victim_req"):
        with pytest.raises(HTTPException) as exc:
            await saml.validate_saml_response(ctx, _b64(xml), bound_request_id=cookie)
        assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_a3_login_sets_browser_binding_cookie(tmp_path) -> None:
    _key, pem = _idp_keypair()
    async with _gateway(
        tmp_path,
        saml_enabled=True,
        saml_idp_entity_id=_IDP,
        saml_idp_sso_url="https://idp.example/sso",
        saml_idp_x509_cert=pem,
        saml_allowed_domains="example.com",
        cookie_secure=True,
    ) as (app, _store), _client(app) as c:
        r = await c.get("/auth/saml/login")
        assert r.status_code == 302
        cookie = r.headers["set-cookie"].lower()
        assert saml.SAML_REQUEST_COOKIE_NAME in cookie
        for attr in ("httponly", "secure", "samesite=none", "path=/auth/saml/acs"):
            assert attr in cookie


# ---------- B1: every agent writer runs the same deploy checks ----------


@pytest.mark.asyncio
async def test_b1_secret_type_check_on_every_writer(tmp_path) -> None:
    async with _gateway(tmp_path) as (app, _store), _client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        base = {"image": "img:1"}
        r = await admin.post(
            "/v1/agents", json={"name": "a1", "spec": {**base, "secretRefs": ["registry-creds"]}}
        )
        assert r.status_code == 400
        r = await admin.post("/v1/agents", json={"name": "a1", "spec": base})
        assert r.status_code == 200

        r = await admin.put(
            "/v1/agents/a1/canary",
            json={"weight": 100, "spec": {"image": "img:2", "secretRefs": ["tls-cert"]}},
        )
        assert r.status_code == 400, r.text
        r = await admin.put(
            "/v1/agents/a1/canary",
            json={"weight": 50, "spec": {"image": "img:2", "imagePullSecrets": ["tls-cert"]}},
        )
        assert r.status_code == 400, r.text
        # A rejected canary leaves no revision behind that could be replayed later.
        revs = (await admin.get("/v1/agents/a1/revisions")).json()
        assert all(rv["image"] != "img:2" for rv in revs)

        r = await admin.post(
            "/v1/agents",
            json={
                "name": "a2",
                "spec": {
                    **base,
                    "canary": {
                        "revision": "x",
                        "weight": 100,
                        "image": "img:2",
                        "secretRefs": ["tls-cert"],
                    },
                },
            },
        )
        assert r.status_code == 400, r.text

        r = await admin.post(
            "/v1/organizations/default/services",
            json={"serviceName": "a3", "image": "img:1", "secretSet": "registry-creds"},
        )
        assert r.status_code == 400, r.text
        # A dockerconfigjson Secret is still fine as an image pull secret.
        r = await admin.post(
            "/v1/organizations/default/services",
            json={"serviceName": "a3", "image": "img:1", "imagePullSecretSet": "registry-creds"},
        )
        assert r.status_code == 200, r.text
        revs = (await admin.get("/v1/agents/a3/revisions")).json()
        assert [rv["note"] for rv in revs] == ["Deployed via Pipecat Cloud compatible API"]


@pytest.mark.asyncio
async def test_b1_rollback_revalidates_stored_spec(tmp_path) -> None:
    k8s = _SecretTypedK8s()
    async with _gateway(tmp_path, k8s=k8s) as (app, _store), _client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        r = await admin.post(
            "/v1/agents", json={"name": "r1", "spec": {"image": "img:1", "secretRefs": ["s1"]}}
        )
        assert r.status_code == 200
        first_rev = r.json()["revision"]
        assert (
            await admin.post("/v1/agents", json={"name": "r1", "spec": {"image": "img:2"}})
        ).status_code == 200

        # "s1" was Opaque when stored; it has since been replaced by a TLS Secret.
        original = k8s.get_secret_type

        async def retyped(name: str, namespace: str) -> str | None:
            return "kubernetes.io/tls" if name == "s1" else await original(name, namespace)

        k8s.get_secret_type = retyped  # type: ignore[method-assign]
        r = await admin.post("/v1/agents/r1/rollback", json={"revision": first_rev})
        assert r.status_code == 400, r.text
        r = await admin.put("/v1/agents/r1/canary", json={"weight": 10, "revision": first_rev})
        assert r.status_code == 400, r.text


@pytest.mark.asyncio
async def test_b1_max_agents_quota_applies_to_compat_route(tmp_path) -> None:
    async with _gateway(tmp_path) as (app, _store), _client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        for n in ("q1", "q2", "q3"):
            r = await admin.post("/v1/agents", json={"name": n, "spec": {"image": "img:1"}})
            assert r.status_code == 200
        assert (
            await admin.put("/v1/quotas/pipecat-agents", json={"maxAgents": 3})
        ).status_code == 200
        r = await admin.post("/v1/agents", json={"name": "q4", "spec": {"image": "img:1"}})
        assert r.status_code == 429
        r = await admin.post(
            "/v1/organizations/default/services", json={"serviceName": "q5", "image": "img:1"}
        )
        assert r.status_code == 429
        # Updating an existing agent is not blocked by the quota.
        r = await admin.post(
            "/v1/organizations/default/services", json={"serviceName": "q1", "image": "img:9"}
        )
        assert r.status_code == 200


# ---------- C1: timeline content is opt-in, redacted for viewers, and expires ----------

from pipecat_k8s_common.auth import (  # noqa: E402
    mint_callback_token,
    runner_callback_key,
    sign_internal_request,
)
from pipecat_k8s_common.models import SessionEventInput, SessionEventsBatchRequest  # noqa: E402
from pipecat_k8s_gateway.session_lifecycle import callback_token_secret  # noqa: E402

_INTERNAL = "probe-int-secret-32-characters-min!!!"


def _signed_events(
    session_id: str, pod: str, events: list[SessionEventInput]
) -> tuple[bytes, dict[str, str]]:
    raw = SessionEventsBatchRequest(podName=pod, events=events).model_dump_json().encode()
    token = mint_callback_token(
        secret=callback_token_secret(SimpleNamespace(settings=_settings_stub())),  # type: ignore[arg-type]
        session_id=session_id,
        pod_name=pod,
        ttl_seconds=600,
    )
    hdrs = {
        "Content-Type": "application/json",
        "X-Pipecat-Callback-Token": token,
        **sign_internal_request(
            runner_callback_key(_INTERNAL, "pipecat-agents", pod),
            raw,
            method="POST",
            path=f"/internal/sessions/{session_id}/events",
        ),
    }
    return raw, hdrs


def _settings_stub() -> GatewaySettings:
    import pathlib

    return _settings(pathlib.Path("/nonexistent"))


def _call_events() -> list[SessionEventInput]:
    return [
        SessionEventInput(
            category="transcript",
            eventType="user.transcript",
            actor="user",
            title="User transcript",
            text="My card number is 4111 1111 1111 1111",
            offsetMs=100,
            turnIndex=1,
        ),
        SessionEventInput(
            category="tool",
            eventType="tool.completed",
            actor="tool",
            title="Tool completed: charge",
            offsetMs=200,
            turnIndex=1,
            payload={"toolName": "charge", "arguments": {"card": "4111"}, "result": {"ok": 1}},
        ),
        SessionEventInput(
            category="llm",
            eventType="llm.response",
            actor="bot",
            title="Assistant response",
            text="Charged.",
            offsetMs=300,
            turnIndex=1,
        ),
    ]


@pytest.mark.asyncio
async def test_c1_content_redacted_unless_agent_opted_in(tmp_path) -> None:
    async with _gateway(tmp_path) as (app, store), _client(app) as admin:
        await _login(admin, ADMIN_EMAIL, ADMIN_PASSWORD)
        for sid, opted_in in (("s-off", False), ("s-on", True)):
            await store.create_session(
                session_id=sid,
                agent_name="bot",
                namespace="pipecat-agents",
                pod_name=f"pod-{sid}",
                revision="abc1234567",
                transport="livekit",
                metadata={"captureTranscripts": opted_in, "captureToolPayloads": opted_in},
            )
            raw, hdrs = _signed_events(sid, f"pod-{sid}", _call_events())
            r = await admin.post(f"/internal/sessions/{sid}/events", content=raw, headers=hdrs)
            assert r.status_code == 200, r.text

        off = (await admin.get("/v1/sessions/s-off/timeline")).json()
        texts = [e["text"] for e in off["events"] if e["category"] in ("transcript", "llm")]
        assert texts == ["[redacted]", "[redacted]"]
        tool = next(e for e in off["events"] if e["category"] == "tool")
        assert tool["payload"]["arguments"] == "[redacted]"
        assert tool["payload"]["toolName"] == "charge"

        on = (await admin.get("/v1/sessions/s-on/timeline")).json()
        assert on["turns"][0]["userText"].startswith("My card number")

        # A viewer in the same namespace sees the timeline shape but not the content.
        await store.create_user(
            email="v@corp.example",
            name="V",
            role="viewer",
            password="ViewerPassword-123!",
            allowed_namespaces=["pipecat-agents"],
        )
        async with _client(app) as viewer:
            await _login(viewer, "v@corp.example", "ViewerPassword-123!")
            tl = (await viewer.get("/v1/sessions/s-on/timeline")).json()
            assert tl["turns"][0]["userText"] == "[redacted]"
            assert tl["turns"][0]["botText"] == "[redacted]"
            assert all(
                e["text"] == "[redacted]"
                for e in tl["events"]
                if e["category"] in ("transcript", "llm") and e["text"]
            )
            assert all(
                e["payload"].get("result") == "[redacted]"
                for e in tl["events"]
                if e["category"] == "tool"
            )


@pytest.mark.asyncio
async def test_c1_finished_sessions_take_no_events_and_old_events_purge(tmp_path) -> None:
    async with _gateway(tmp_path) as (app, store), _client(app) as c:
        await store.create_session(
            session_id="s-done",
            agent_name="bot",
            namespace="pipecat-agents",
            pod_name="pod-done",
            revision="abc1234567",
            transport="livekit",
        )
        await store.complete_session("s-done", status="completed", exit_reason="hangup")
        # Within the final-flush grace window the runner's last batch is still accepted ...
        raw, hdrs = _signed_events("s-done", "pod-done", _call_events()[:1])
        assert (
            await c.post("/internal/sessions/s-done/events", content=raw, headers=hdrs)
        ).status_code == 200
        # ... after it, nothing is.
        async with store.session_factory() as db:
            from pipecat_k8s_gateway.db import SessionRow

            row = await db.get(SessionRow, "s-done")
            row.ended_at = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)
            await db.commit()
        raw, hdrs = _signed_events("s-done", "pod-done", _call_events()[1:])
        assert (
            await c.post("/internal/sessions/s-done/events", content=raw, headers=hdrs)
        ).status_code == 409

        before = len((await store.get_session_timeline("s-done")).events)
        assert before > 0
        assert await store.purge_session_events(dt.datetime.now(dt.UTC) - dt.timedelta(days=1)) == 0
        purged = await store.purge_session_events(dt.datetime.now(dt.UTC) + dt.timedelta(seconds=1))
        assert purged == before
        assert (await store.get_session_timeline("s-done")).events == []


# ---------- C4: LiveKit room names cannot collide across tenants ----------


def test_c4_livekit_room_prefix_is_unambiguous() -> None:
    from pipecat_k8s_gateway.routes.public import livekit_room_for

    # Previously both became "acme-prod-support".
    assert livekit_room_for("acme", "prod-support") != livekit_room_for("acme-prod", "support")
    # A caller cannot pre-supply the prefix to land in another tenant's room.
    assert livekit_room_for("acme", "acme-prod_support") != livekit_room_for("acme-prod", "support")
    assert livekit_room_for("acme-prod", "support") == "acme-prod_support"


# ---------- D2: origin check on cookie-authenticated writes ----------


@pytest.mark.asyncio
async def test_d2_cookie_writes_require_same_origin(tmp_path) -> None:
    async with _gateway(tmp_path) as (app, _store), _client(app) as c:
        await _login(c, ADMIN_EMAIL, ADMIN_PASSWORD)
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
        async with _client(app) as bearer:
            r = await bearer.get(
                "/v1/agents",
                headers={"Authorization": f"Bearer {key}", "Sec-Fetch-Site": "cross-site"},
            )
            assert r.status_code == 200


# ---------- E2: startup check covers static keys and auth_mode ----------


def test_e2_startup_check_rejects_weak_static_keys_and_optional_mode(tmp_path) -> None:
    strong = "k" * 40
    for overrides, needle in (
        ({"private_api_keys": "dev-token"}, "PIPECAT_PRIVATE_API_KEYS entry 1"),
        ({"public_api_keys": f"{strong},pk_dev_test"}, "PIPECAT_PUBLIC_API_KEYS entry 2"),
        ({"private_api_keys": "short-key"}, "shorter than"),
        ({"auth_mode": "optional"}, "PIPECAT_AUTH_MODE=optional"),
    ):
        problems = " | ".join(_settings(tmp_path, **overrides).security_problems())
        assert needle in problems, (overrides, problems)
    ok = _settings(tmp_path, private_api_keys=strong).security_problems()
    assert not [p for p in ok if "API_KEYS" in p]


# ---------- E5: ingress clients are told apart ----------


def test_e5_trusted_proxies_honoured_without_nginx_header() -> None:
    from pipecat_k8s_gateway.rate_limit import client_ip
    from starlette.requests import Request

    settings = GatewaySettings(
        proxy_shared_secret="p" * 40, trusted_proxies="10.0.0.0/8", jwt_secret="j" * 40
    )
    app = SimpleNamespace(state=SimpleNamespace(ctx=SimpleNamespace(settings=settings)))

    def req(peer: str, headers: dict[str, str]) -> Request:
        return Request(
            {
                "type": "http",
                "app": app,
                "client": (peer, 1234),
                "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            }
        )

    # Ingress controller (trusted) in front of the gateway, no nginx header.
    assert client_ip(req("10.1.2.3", {"X-Forwarded-For": "203.0.113.7"})) == "203.0.113.7"
    # Untrusted peer cannot spoof.
    assert client_ip(req("198.51.100.9", {"X-Forwarded-For": "203.0.113.7"})) == "198.51.100.9"
    # nginx with the right secret.
    good = {"X-Pipecat-Proxy-Secret": "p" * 40, "X-Forwarded-For": "203.0.113.8"}
    assert client_ip(req("10.9.9.9", good)) == "203.0.113.8"
    # A wrong secret is never trusted, even from a trusted CIDR.
    bad = {"X-Pipecat-Proxy-Secret": "nope", "X-Forwarded-For": "203.0.113.8"}
    assert client_ip(req("10.9.9.9", bad)) == "10.9.9.9"


# ---------- E4 / E6: operator backstops ----------


def test_e4_operator_detects_rewritten_isolation_policy() -> None:
    from pipecat_k8s_operator.main import policy_spec_enforces

    expected = {
        "podSelector": {"matchLabels": {"app.kubernetes.io/managed-by": "pipecat-operator"}},
        "policyTypes": ["Ingress", "Egress"],
        "egress": [{"to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": ["10.0.0.0/8"]}}]}],
    }
    # API-server defaults (protocol) are tolerated.
    live = {
        **expected,
        "egress": [
            {
                "to": [{"ipBlock": {"cidr": "0.0.0.0/0", "except": ["10.0.0.0/8"]}}],
                "ports": None,
            }
        ],
    }
    assert policy_spec_enforces(expected, live)
    # Widened: except-list removed, extra ingress allowed, selector changed, extra egress rule.
    assert not policy_spec_enforces(
        expected, {**expected, "egress": [{"to": [{"ipBlock": {"cidr": "0.0.0.0/0"}}]}]}
    )
    assert not policy_spec_enforces(expected, {**expected, "ingress": [{}]})
    assert not policy_spec_enforces(expected, {**expected, "podSelector": {"matchLabels": {}}})
    assert not policy_spec_enforces(
        expected, {**expected, "egress": [*expected["egress"], {}]}
    )


def test_e6_unlisted_resource_names_are_dropped() -> None:
    from pipecat_k8s_common.profiles import resolve_resources

    res = resolve_resources(
        "agent-1x",
        {
            "limits": {"amd.com/gpu": "8", "hugepages-2Mi": "1Gi", "ephemeral-storage": "2Gi"},
            "requests": {"example.com/fpga": "1"},
        },
    )
    assert "amd.com/gpu" not in res["limits"] and "hugepages-2Mi" not in res["limits"]
    assert "example.com/fpga" not in res["requests"]
    assert res["limits"]["ephemeral-storage"] == "2Gi"


# ---------- A4: Response-level signatures, alone and with an Assertion signature ----------


def _sign_response(xml: bytes, key: rsa.RSAPrivateKey, cert_pem: str) -> bytes:
    root = LET.fromstring(xml)
    signed = XMLSigner(method=methods.enveloped, c14n_algorithm=_EXC).sign(
        root, key=key, cert=cert_pem, reference_uri=root.get("ID")
    )
    return LET.tostring(signed)


def _unsigned_response(ctx: Any, req_id: str, assertion_id: str) -> bytes:
    cfg = ctx.settings
    exp = (dt.datetime.now(dt.UTC) + dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    acs, aud = cfg.resolved_saml_acs_url(), cfg.resolved_saml_sp_entity_id()
    return (
        f'<saml2p:Response xmlns:saml2p="{saml.NS_SAMLP}" ID="_resp_{assertion_id}" '
        f'Version="2.0" InResponseTo="{req_id}" Destination="{acs}">'
        '<saml2p:Status><saml2p:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/>'
        f'</saml2p:Status><saml2:Assertion xmlns:saml2="{saml.NS_SAML}" ID="{assertion_id}" '
        f'Version="2.0"><saml2:Issuer>{_IDP}</saml2:Issuer><saml2:Subject>'
        "<saml2:NameID>bob@example.com</saml2:NameID><saml2:SubjectConfirmation "
        'Method="urn:oasis:names:tc:SAML:2.0:cm:bearer"><saml2:SubjectConfirmationData '
        f'NotOnOrAfter="{exp}" Recipient="{acs}"/></saml2:SubjectConfirmation></saml2:Subject>'
        f'<saml2:Conditions NotOnOrAfter="{exp}"><saml2:AudienceRestriction><saml2:Audience>'
        f"{aud}</saml2:Audience></saml2:AudienceRestriction></saml2:Conditions>"
        "</saml2:Assertion></saml2p:Response>"
    ).encode()


@pytest.mark.asyncio
async def test_a4_response_signed_and_doubly_signed_responses_verify() -> None:
    key, pem = _idp_keypair()
    ctx = _saml_ctx(pem)

    # Response signed only (InResponseTo lives on the signed Response).
    await _outstanding(ctx, "_r1")
    xml = _sign_response(_unsigned_response(ctx, "_r1", "_ra1"), key, pem)
    result = await saml.validate_saml_response(ctx, _b64(xml), bound_request_id="_r1")
    assert result.subject == "bob@example.com"

    # Assertion and Response both signed.
    await _outstanding(ctx, "_r2")
    inner = LET.fromstring(_unsigned_response(ctx, "_r2", "_ra2"))
    assertion = inner.find(f"{{{saml.NS_SAML}}}Assertion")
    signed_assertion = XMLSigner(method=methods.enveloped, c14n_algorithm=_EXC).sign(
        assertion, key=key, cert=pem, reference_uri="_ra2"
    )
    inner.replace(assertion, signed_assertion)
    xml = _sign_response(LET.tostring(inner), key, pem)
    result = await saml.validate_saml_response(ctx, _b64(xml), bound_request_id="_r2")
    assert result.subject == "bob@example.com"

    # Tampering with a signed Response is caught.
    await _outstanding(ctx, "_r3")
    xml = _sign_response(_unsigned_response(ctx, "_r3", "_ra3"), key, pem)
    with pytest.raises(HTTPException) as exc:
        await saml.validate_saml_response(
            ctx, _b64(xml.replace(b"bob@example.com", b"eve@example.com")), bound_request_id="_r3"
        )
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_a3_unsigned_response_in_response_to_does_not_count() -> None:
    """Only the Assertion is signed and carries no InResponseTo: an InResponseTo added to the
    unsigned Response must not turn an unsolicited assertion into a solicited one."""
    key, pem = _idp_keypair()
    ctx = _saml_ctx(pem)
    await _outstanding(ctx, "_victim")
    doc = LET.fromstring(_signxml_response(ctx, key, pem, req_id=None, assertion_id="_u1"))
    doc.set("InResponseTo", "_victim")
    with pytest.raises(HTTPException) as exc:
        await saml.validate_saml_response(
            ctx, _b64(LET.tostring(doc)), bound_request_id="_victim"
        )
    assert exc.value.status_code == 401


@pytest.mark.asyncio
async def test_e4_rendered_policy_survives_api_round_trip() -> None:
    """The chart's real isolation spec, as the API server hands it back, passes the check."""
    import json as _json
    import shutil
    import subprocess

    from kubernetes_asyncio.client import ApiClient
    from pipecat_k8s_operator.main import policy_spec_enforces

    if shutil.which("helm") is None:
        pytest.skip("helm binary not available")
    import yaml

    rendered = subprocess.run(
        [
            "helm", "template", "t", "charts/pipecat-kubernetes",
            "--set", "global.productionGuard=false",
            "--show-only", "templates/operator.yaml",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    env = next(
        e
        for d in yaml.safe_load_all(rendered)
        if d and d.get("kind") == "Deployment"
        for c in d["spec"]["template"]["spec"]["containers"]
        for e in c.get("env", [])
        if e["name"] == "PIPECAT_AGENT_NETWORK_POLICY_SPEC_JSON"
    )
    expected = _json.loads(env["value"])

    api = ApiClient()
    model = api._ApiClient__deserialize(expected, "V1NetworkPolicySpec")
    round_tripped = api.sanitize_for_serialization(model)

    def drop_empty(v: Any) -> Any:  # the API server omits empty lists and maps
        if isinstance(v, dict):
            return {k: drop_empty(x) for k, x in v.items() if x not in ([], {}, None)}
        if isinstance(v, list):
            return [drop_empty(x) for x in v]
        return v

    assert policy_spec_enforces(expected, round_tripped)
    assert policy_spec_enforces(expected, drop_empty(round_tripped))
    await api.close()
