"""Single sign-on: OIDC group mapping, OAuth2 login CSRF and account linking, and SAML response
verification (signatures, canonicalisation, wrapping, request binding)."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import fakeredis.aioredis
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from cryptography.x509.oid import NameOID
from fastapi import HTTPException
from lxml import etree as LET
from signxml import XMLSigner, methods
from voiceplane_gateway import saml
from voiceplane_gateway.auth_service import map_oidc_groups
from voiceplane_gateway.config import GatewaySettings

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
    sig_uri = f"{_DS}rsa-sha1" if sha1 else "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"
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


def test_oidc_group_to_role_and_namespace_sync() -> None:
    role_map = {
        "platform-sysadmins": "system_admin",
        "sales-admins": "admin",
        "sales-ops": "operator",
        "support-ro": "viewer",
    }
    ns_map = {
        "sales-admins": ["team-sales"],
        "sales-ops": ["team-sales"],
        "support-ro": ["team-support"],
    }

    role, nss = map_oidc_groups(["sales-ops", "support-ro"], role_map, ns_map)
    assert role == "operator"
    assert nss == ["team-sales", "team-support"]

    org_admin_role, org_admin_nss = map_oidc_groups(["sales-admins"], role_map, ns_map)
    assert org_admin_role == "admin"
    assert org_admin_nss == ["team-sales"]

    sys_role, sys_nss = map_oidc_groups(["platform-sysadmins", "sales-ops"], role_map, ns_map)
    assert sys_role == "system_admin"
    assert sys_nss == ["*"]


# Security remediation, finding H-5.
async def test_oauth2_csrf_and_privilege_revocation(
    tmp_path: Path, gateway_app, asgi_client, store
) -> None:
    app = gateway_app(
        auth_mode="enforced",
        jwt_secret="h5-jwt-secret-32-chars-minimum-ok",
        oauth2_enabled=True,
        oauth2_authorize_url="https://idp.example.com/authorize",
        oauth2_token_url="https://idp.example.com/token",
        oauth2_userinfo_url="https://idp.example.com/userinfo",
        oauth2_client_id="cid",
        oauth2_client_secret="csec",
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    async with app.router.lifespan_context(app):
        async with asgi_client(app) as client:
            # Login sets HttpOnly OAuth state cookie
            redir = await client.get("/auth/oauth2/login", follow_redirects=False)
            assert redir.status_code == 302
            assert "voiceplane_oauth_state" in redir.cookies

            # Callback without matching cookie rejected (Login CSRF protection)
            client.cookies.clear()
            cb_csrf = await client.get(
                "/auth/oauth2/callback?code=abc&state=forged",
                follow_redirects=False,
            )
            assert cb_csrf.status_code == 400

        # Refuse OAuth2 auto-linking over an existing local admin account
        with pytest.raises(ValueError, match="already exists"):
            await store.upsert_federated_user(
                provider="oauth2",
                email=app.state.ctx.settings.admin_email,
                name="Attacker",
                subject="evil-sub",
            )
        # L5: an existing OAuth2 account is never re-linked to a different subject by email
        victim = await store.upsert_federated_user(
            provider="oauth2", email="victim@example.com", name="Victim", subject="victim-sub"
        )
        assert victim.role == "viewer"  # H3: no "first user becomes system_admin"
        with pytest.raises(ValueError, match="already exists"):
            await store.upsert_federated_user(
                provider="oauth2",
                email="victim@example.com",
                name="Attacker",
                subject="attacker-sub",
            )
        admin = await store.upsert_federated_user(
            provider="oauth2",
            email="boss@example.com",
            name="Boss",
            subject="boss-sub",
            admin_emails=["boss@example.com"],
        )
        assert admin.role == "system_admin"

        # Group removal revokes role and namespaces when sync_role/sync_namespaces=True
        u1 = await store.upsert_federated_user(
            provider="oauth2",
            email="dev@example.com",
            name="Dev",
            subject="sub-1",
            default_role="viewer",
            synced_role="admin",
            allowed_namespaces=["team-sales"],
            sync_role=True,
            sync_namespaces=True,
        )
        assert u1.role == "admin" and u1.allowedNamespaces == ["team-sales"]

        u2 = await store.upsert_federated_user(
            provider="oauth2",
            email="dev@example.com",
            name="Dev",
            subject="sub-1",
            default_role="viewer",
            synced_role=None,
            allowed_namespaces=None,
            default_namespace="voiceplane-agents",
            sync_role=True,
            sync_namespaces=True,
        )
        assert u2.role == "viewer" and u2.allowedNamespaces == ["voiceplane-agents"]


# Post-remediation review 2026-11-24, finding A4.
@pytest.mark.parametrize("pfx,dsp", [("saml2", "ds"), ("saml", "dsig")])
async def test_saml_accepts_spec_conformant_exc_c14n_signatures(pfx, dsp) -> None:
    key, pem = _idp_keypair()
    ctx = _saml_ctx(pem)
    await _outstanding(ctx, "_req1")
    xml = _handwritten_exc_c14n_response(ctx, key, pfx, dsp, "_req1")
    result = await saml.validate_saml_response(ctx, _b64(xml), bound_request_id="_req1")
    assert result.email == "alice@example.com"


# Post-remediation review 2026-11-24, finding A4.
async def test_saml_rejects_sha1_and_wrong_key() -> None:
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


# Post-remediation review 2026-11-24, finding A4.
async def test_saml_utf16_doctype_rejected_before_parsing() -> None:
    _key, pem = _idp_keypair()
    ctx = _saml_ctx(pem)
    doc = (
        '<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE r [<!ENTITY a "AAAA">]><r>&a;</r>'
    ).encode("utf-16")
    with pytest.raises(HTTPException) as exc:
        await saml.validate_saml_response(ctx, _b64(doc))
    assert exc.value.status_code == 400


# Post-remediation review 2026-11-24, finding A4.
async def test_saml_comment_cannot_truncate_nameid() -> None:
    key, pem = _idp_keypair()
    ctx = _saml_ctx(pem, saml_allowed_domains="", saml_allow_open_registration=True)
    await _outstanding(ctx, "_req")
    xml = _signxml_response(
        ctx, key, pem, req_id="_req", nameid_xml="admin@example.com<!-- x -->.evil.org"
    )
    result = await saml.validate_saml_response(ctx, _b64(xml), bound_request_id="_req")
    assert result.subject == "admin@example.com.evil.org"


# Post-remediation review 2026-11-24, finding A4.
async def test_saml_signature_wrapping_reads_only_the_signed_assertion() -> None:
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


# Post-remediation review 2026-11-24, finding A4.
async def test_saml_response_signed_and_doubly_signed_responses_verify() -> None:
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


# Post-remediation review 2026-11-24, finding A3.
async def test_saml_unsolicited_and_unbound_responses_rejected() -> None:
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


# Post-remediation review 2026-11-24, finding A3.
async def test_saml_unsigned_response_in_response_to_does_not_count() -> None:
    """Only the Assertion is signed and carries no InResponseTo: an InResponseTo added to the
    unsigned Response must not turn an unsolicited assertion into a solicited one."""
    key, pem = _idp_keypair()
    ctx = _saml_ctx(pem)
    await _outstanding(ctx, "_victim")
    doc = LET.fromstring(_signxml_response(ctx, key, pem, req_id=None, assertion_id="_u1"))
    doc.set("InResponseTo", "_victim")
    with pytest.raises(HTTPException) as exc:
        await saml.validate_saml_response(ctx, _b64(LET.tostring(doc)), bound_request_id="_victim")
    assert exc.value.status_code == 401


# Post-remediation review 2026-11-24, finding A3.
async def test_saml_login_sets_browser_binding_cookie(hardened_gateway, asgi_client) -> None:
    _key, pem = _idp_keypair()
    async with (
        hardened_gateway(
            saml_enabled=True,
            saml_idp_entity_id=_IDP,
            saml_idp_sso_url="https://idp.example/sso",
            saml_idp_x509_cert=pem,
            saml_allowed_domains="example.com",
            cookie_secure=True,
        ) as (app, _store),
        asgi_client(app) as c,
    ):
        r = await c.get("/auth/saml/login")
        assert r.status_code == 302
        cookie = r.headers["set-cookie"].lower()
        assert saml.SAML_REQUEST_COOKIE_NAME in cookie
        for attr in ("httponly", "secure", "samesite=none", "path=/auth/saml/acs"):
            assert attr in cookie
