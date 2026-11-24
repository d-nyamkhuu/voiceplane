"""Hardened SAML 2.0 Service Provider (SP) implementation.

Security properties enforced on every SAMLResponse:
- Parsed with ``defusedxml`` first: any DTD, entity declaration or external reference is rejected
  before the document reaches a signature library (blocks XXE and entity expansion, including
  in UTF-16 documents).
- The XML signature is verified by ``signxml`` (a maintained XMLDSig implementation that honours
  the declared canonicalization and transforms) against the pinned IdP certificate. Only
  RSA/ECDSA with SHA-256 or stronger and exactly one Reference are accepted.
- Every value that drives sign-in is read from the element signxml returns as signed (the
  canonical signed bytes, re-parsed, so comments cannot truncate a NameID) and never from the
  original parse, which defeats XML Signature Wrapping.
- The response must answer an AuthnRequest issued to *this browser* (A3): ``InResponseTo`` must
  equal the request ID held in an HttpOnly cookie set by ``/auth/saml/login`` and must still be
  outstanding in Redis. IdP-initiated sign-on is refused unless explicitly enabled.
- Issuer, Destination, Recipient, AudienceRestriction and NotBefore/NotOnOrAfter (with bounded
  clock skew) are enforced, and each Assertion ID is accepted once.
"""

from __future__ import annotations

import base64
import secrets
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from defusedxml import ElementTree as DefusedET
from defusedxml.common import DefusedXmlException
from fastapi import HTTPException
from signxml import DigestAlgorithm, SignatureConfiguration, SignatureMethod, XMLVerifier
from signxml.exceptions import SignXMLException

from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.context import GatewayContext

NS_SAMLP = "urn:oasis:names:tc:SAML:2.0:protocol"
NS_SAML = "urn:oasis:names:tc:SAML:2.0:assertion"
NS_MD = "urn:oasis:names:tc:SAML:2.0:metadata"
NS_DS = "http://www.w3.org/2000/09/xmldsig#"

MAX_SAML_XML_BYTES = 256 * 1024
# HttpOnly cookie binding an outstanding AuthnRequest ID to the browser that started it (A3).
SAML_REQUEST_COOKIE_NAME = "pipecat_saml_req"
SAML_REQUEST_TTL_SECONDS = 600

# SHA-1 is not accepted for signatures or digests (A4).
_ALLOWED_SIGNATURE_METHODS = frozenset(
    {
        SignatureMethod.RSA_SHA256,
        SignatureMethod.RSA_SHA384,
        SignatureMethod.RSA_SHA512,
        SignatureMethod.ECDSA_SHA256,
        SignatureMethod.ECDSA_SHA384,
        SignatureMethod.ECDSA_SHA512,
    }
)
_ALLOWED_DIGESTS = frozenset(
    {DigestAlgorithm.SHA256, DigestAlgorithm.SHA384, DigestAlgorithm.SHA512}
)
_BEARER_METHOD = "urn:oasis:names:tc:SAML:2.0:cm:bearer"


_EMAIL_ATTR_CANDIDATES = (
    "email",
    "mail",
    "emailAddress",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress",
    "urn:oid:0.9.2342.19200300.100.1.3",
)
_NAME_ATTR_CANDIDATES = (
    "name",
    "displayName",
    "cn",
    "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/name",
    "http://schemas.microsoft.com/identity/claims/displayname",
)
_GROUPS_ATTR_CANDIDATES = (
    "groups",
    "memberOf",
    "Role",
    "http://schemas.microsoft.com/ws/2008/06/identity/claims/groups",
    "http://schemas.xmlsoap.org/claims/Group",
)


@dataclass
class SamlAssertionResult:
    email: str
    name: str
    subject: str
    groups: list[str]
    assertion_id: str


def _saml_req_key(request_id: str) -> str:
    return f"pipecat:saml:req:{request_id}"


def _saml_replay_key(assertion_id: str) -> str:
    return f"pipecat:saml:used:{assertion_id}"


def _parse_iso_utc(raw: str) -> datetime:
    val = raw.strip()
    if val.endswith("Z"):
        val = val[:-1] + "+00:00"
    dt = datetime.fromisoformat(val)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def load_idp_certificate(raw_cert: str) -> x509.Certificate:
    """Load an X.509 certificate from PEM or bare base64 DER string."""
    cleaned = raw_cert.strip()
    if not cleaned:
        raise ValueError("SAML IdP X.509 certificate is empty")
    if "BEGIN CERTIFICATE" in cleaned:
        return x509.load_pem_x509_certificate(cleaned.encode("ascii"))
    b64_body = "".join(cleaned.split())
    pem = (
        "-----BEGIN CERTIFICATE-----\n"
        + "\n".join(b64_body[i : i + 64] for i in range(0, len(b64_body), 64))
        + "\n-----END CERTIFICATE-----\n"
    )
    return x509.load_pem_x509_certificate(pem.encode("ascii"))


def safe_parse_xml(xml_bytes: bytes) -> ET.Element:
    """Parse untrusted XML, rejecting DTDs, entities, external references and oversized input."""
    if len(xml_bytes) > MAX_SAML_XML_BYTES:
        raise HTTPException(status_code=400, detail="SAML XML payload exceeds maximum allowed size")
    try:
        return DefusedET.fromstring(
            xml_bytes, forbid_dtd=True, forbid_entities=True, forbid_external=True
        )
    except DefusedXmlException as exc:
        raise HTTPException(
            status_code=400, detail="SAML XML contains forbidden DTD or ENTITY declarations"
        ) from exc
    except ET.ParseError as exc:
        raise HTTPException(status_code=400, detail=f"Malformed SAML XML: {exc}") from exc


def _verify_signed_element(xml_bytes: bytes, location: str, cert_pem: str) -> Any:
    """Verify one enveloped signature at ``location`` and return the signed element (lxml)."""
    config = SignatureConfiguration(
        location=location,
        expect_references=1,
        signature_methods=_ALLOWED_SIGNATURE_METHODS,
        digest_algorithms=_ALLOWED_DIGESTS,
    )
    try:
        result = XMLVerifier().verify(xml_bytes, x509_cert=cert_pem, expect_config=config)
    except SignXMLException as exc:
        raise HTTPException(status_code=401, detail="Invalid SAML XML signature") from exc
    except Exception as exc:  # malformed input that signxml cannot process
        raise HTTPException(status_code=401, detail="Invalid SAML XML signature") from exc
    signed = result.signed_xml
    if signed is None:
        raise HTTPException(status_code=401, detail="Invalid SAML XML signature")
    return signed


def build_sp_metadata_xml(settings: GatewaySettings) -> str:
    """Render standard SAML 2.0 Service Provider Metadata XML for IdP setup (Okta/Entra/etc.)."""
    entity_id = settings.resolved_saml_sp_entity_id()
    acs_url = settings.resolved_saml_acs_url()
    ET.register_namespace("md", NS_MD)
    ed = ET.Element(f"{{{NS_MD}}}EntityDescriptor", {"entityID": entity_id})
    sp = ET.SubElement(
        ed,
        f"{{{NS_MD}}}SPSSODescriptor",
        {
            "AuthnRequestsSigned": "false",
            "WantAssertionsSigned": "true",
            "protocolSupportEnumeration": NS_SAMLP,
        },
    )
    name_id_fmt = ET.SubElement(sp, f"{{{NS_MD}}}NameIDFormat")
    name_id_fmt.text = "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress"
    ET.SubElement(
        sp,
        f"{{{NS_MD}}}AssertionConsumerService",
        {
            "Binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST",
            "Location": acs_url,
            "index": "1",
            "isDefault": "true",
        },
    )
    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(ed, encoding="unicode")


async def build_authn_request_redirect(
    ctx: GatewayContext, relay_state: str | None = None
) -> tuple[str, str]:
    """Create a SAML 2.0 AuthnRequest, store its ID in Redis, and return (redirect_url, req_id)."""
    cfg = ctx.settings
    if not cfg.saml_idp_sso_url:
        raise HTTPException(status_code=500, detail="SAML IdP SSO URL is not configured")

    req_id = f"_pipecat_{secrets.token_hex(16)}"
    issue_instant = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    sp_entity_id = cfg.resolved_saml_sp_entity_id()
    acs_url = cfg.resolved_saml_acs_url()

    ET.register_namespace("samlp", NS_SAMLP)
    ET.register_namespace("saml", NS_SAML)
    authn_req = ET.Element(
        f"{{{NS_SAMLP}}}AuthnRequest",
        {
            "ID": req_id,
            "Version": "2.0",
            "IssueInstant": issue_instant,
            "Destination": cfg.saml_idp_sso_url,
            "AssertionConsumerServiceURL": acs_url,
            "ProtocolBinding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST",
        },
    )
    issuer = ET.SubElement(authn_req, f"{{{NS_SAML}}}Issuer")
    issuer.text = sp_entity_id
    ET.SubElement(
        authn_req,
        f"{{{NS_SAMLP}}}NameIDPolicy",
        {
            "Format": "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress",
            "AllowCreate": "true",
        },
    )

    xml_bytes = ET.tostring(authn_req, encoding="utf-8")
    # SAML HTTP-Redirect binding uses raw DEFLATE (no zlib header/checksum -> wbits=-15)
    compressor = zlib.compressobj(level=9, method=zlib.DEFLATED, wbits=-15)
    deflated = compressor.compress(xml_bytes) + compressor.flush()
    encoded = base64.b64encode(deflated).decode("ascii")

    await ctx.redis.set(_saml_req_key(req_id), "1", ex=SAML_REQUEST_TTL_SECONDS)

    params: dict[str, str] = {"SAMLRequest": encoded}
    if relay_state:
        params["RelayState"] = relay_state
    sep = "&" if "?" in cfg.saml_idp_sso_url else "?"
    return f"{cfg.saml_idp_sso_url}{sep}{urlencode(params)}", req_id


def saml_identity_admitted(ctx: GatewayContext, email: str, groups: list[str]) -> bool:
    """Only admit SAML identities matched by allowed domain, mapped group, or admin email."""
    cfg = ctx.settings
    if cfg.saml_allow_open_registration:
        return True
    if email in cfg.parsed_saml_admin_emails():
        return True
    if cfg.parsed_saml_allowed_domains():
        return True  # domain already checked by caller
    group_map = cfg.parsed_saml_group_role_map()
    return bool(group_map) and any(g in group_map for g in groups)


def _extract_attributes(assertion: Any) -> dict[str, list[str]]:
    attrs: dict[str, list[str]] = {}
    for stmt in assertion.findall(f"{{{NS_SAML}}}AttributeStatement"):
        for attr in stmt.findall(f"{{{NS_SAML}}}Attribute"):
            name = (attr.get("Name") or "").strip()
            friendly = (attr.get("FriendlyName") or "").strip()
            vals = [
                (v.text or "").strip()
                for v in attr.findall(f"{{{NS_SAML}}}AttributeValue")
                if (v.text or "").strip()
            ]
            if not vals:
                continue
            if name:
                attrs.setdefault(name, []).extend(vals)
            if friendly and friendly != name:
                attrs.setdefault(friendly, []).extend(vals)
    return attrs


async def validate_saml_response(
    ctx: GatewayContext, saml_response_b64: str, bound_request_id: str | None = None
) -> SamlAssertionResult:
    """Validate a base64-encoded SAMLResponse from the ACS HTTP-POST binding.

    ``bound_request_id`` is the AuthnRequest ID from this browser's SAML request cookie.
    """
    cfg = ctx.settings
    try:
        xml_bytes = base64.b64decode(saml_response_b64, validate=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 SAMLResponse") from exc

    # defusedxml gate first: nothing with a DTD or entity reaches the signature library.
    root = safe_parse_xml(xml_bytes)
    if root.tag != f"{{{NS_SAMLP}}}Response":
        raise HTTPException(status_code=400, detail="Expected samlp:Response root element")

    # 1. Check StatusCode == Success
    status_code_el = root.find(f"{{{NS_SAMLP}}}Status/{{{NS_SAMLP}}}StatusCode")
    status_val = status_code_el.get("Value") if status_code_el is not None else ""
    if status_val != "urn:oasis:names:tc:SAML:2.0:status:Success":
        raise HTTPException(
            status_code=401,
            detail=f"SAML authentication failed (status: {status_val or 'unknown'})",
        )

    if len(root.findall(f"{{{NS_SAML}}}Assertion")) != 1:
        raise HTTPException(
            status_code=401, detail="SAML Response must contain exactly one Assertion"
        )

    # 2. Verify the XML signature against the pinned IdP certificate. Everything below reads
    #    the assertion from the element signxml returns as signed (anti-XSW).
    try:
        cert_pem = (
            load_idp_certificate(cfg.saml_idp_x509_cert)
            .public_bytes(serialization.Encoding.PEM)
            .decode("ascii")
        )
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=f"Invalid SAML IdP X.509 certificate configuration: {exc}"
        ) from exc

    assertion_tag = f"{{{NS_SAML}}}Assertion"
    if root.find(f"{{{NS_DS}}}Signature") is not None:
        signed_response = _verify_signed_element(xml_bytes, "./", cert_pem)
        if signed_response.tag != f"{{{NS_SAMLP}}}Response":
            raise HTTPException(status_code=401, detail="SAML signature does not cover Response")
        signed_assertions = signed_response.findall(assertion_tag)
        if len(signed_assertions) != 1:
            raise HTTPException(
                status_code=401, detail="SAML Response must contain exactly one Assertion"
            )
        assertion = signed_assertions[0]
        # The Response is signed, so its own attributes are trustworthy too.
        response_attrs = signed_response
    elif root.find(f"{assertion_tag}/{{{NS_DS}}}Signature") is not None:
        assertion = _verify_signed_element(xml_bytes, f"./{assertion_tag}/", cert_pem)
        if assertion.tag != assertion_tag:
            raise HTTPException(status_code=401, detail="SAML signature does not cover Assertion")
        response_attrs = root
    else:
        raise HTTPException(
            status_code=401, detail="SAML Response/Assertion is not cryptographically signed"
        )

    # 3. Verify Issuer matches configured IdP EntityID
    issuer_el = assertion.find(f"{{{NS_SAML}}}Issuer")
    issuer = (issuer_el.text or "").strip() if issuer_el is not None else ""
    if not issuer or issuer != cfg.saml_idp_entity_id.strip():
        raise HTTPException(status_code=401, detail="SAML Issuer does not match configured IdP")

    acs_url = cfg.resolved_saml_acs_url()
    now = datetime.now(UTC)
    skew = timedelta(seconds=max(0, cfg.saml_clock_skew_seconds))

    # 4. Bearer SubjectConfirmationData is mandatory (Web Browser SSO profile): its Recipient
    #    must be our ACS URL and it must carry an expiry.
    scd = None
    for sc in assertion.findall(f"{{{NS_SAML}}}Subject/{{{NS_SAML}}}SubjectConfirmation"):
        if (sc.get("Method") or _BEARER_METHOD) == _BEARER_METHOD:
            scd = sc.find(f"{{{NS_SAML}}}SubjectConfirmationData")
            if scd is not None:
                break
    if scd is None:
        raise HTTPException(
            status_code=401, detail="SAML Assertion has no bearer SubjectConfirmationData"
        )
    recipient = (scd.get("Recipient") or "").strip()
    if recipient != acs_url:
        raise HTTPException(status_code=401, detail="SAML Recipient does not match ACS URL")
    scd_not_on_or_after = (scd.get("NotOnOrAfter") or "").strip()
    if not scd_not_on_or_after:
        raise HTTPException(status_code=401, detail="SAML SubjectConfirmation has no expiry")
    if now >= _parse_iso_utc(scd_not_on_or_after) + skew:
        raise HTTPException(status_code=401, detail="SAML SubjectConfirmation has expired")

    # 5. Destination, when sent, must be our ACS URL.
    dest = (response_attrs.get("Destination") or "").strip()
    if dest and dest != acs_url:
        raise HTTPException(status_code=401, detail="SAML Response Destination mismatch")

    # 6. Bind the response to an AuthnRequest this browser started (A3).
    resp_irt = (response_attrs.get("InResponseTo") or "").strip()
    scd_irt = (scd.get("InResponseTo") or "").strip()
    if resp_irt and scd_irt and resp_irt != scd_irt:
        raise HTTPException(status_code=401, detail="SAML InResponseTo mismatch")
    # Only a signed value may mark the response as solicited: the Response's own attribute
    # counts only when the Response itself is signed.
    response_signed = response_attrs is not root
    in_response_to = scd_irt or (resp_irt if response_signed else "")
    if in_response_to:
        if not bound_request_id or not secrets.compare_digest(
            in_response_to.encode(), bound_request_id.encode()
        ):
            raise HTTPException(
                status_code=401,
                detail="SAML response does not answer a sign-in started in this browser",
            )
        consumed = await ctx.redis.getdel(_saml_req_key(in_response_to))
        if not consumed:
            raise HTTPException(
                status_code=401, detail="SAML InResponseTo is unknown, expired, or already used"
            )
    elif not cfg.saml_allow_idp_initiated:
        raise HTTPException(
            status_code=401,
            detail="Unsolicited (IdP-initiated) SAML responses are not accepted; "
            "start sign-in from this site",
        )

    # 7. Assertion ID (replay protection below)
    assertion_id = (assertion.get("ID") or "").strip()
    if not assertion_id:
        raise HTTPException(status_code=401, detail="SAML Assertion is missing an ID")

    # 8. Verify Conditions (NotBefore, NotOnOrAfter, AudienceRestriction)
    conditions = assertion.find(f"{{{NS_SAML}}}Conditions")
    if conditions is None:
        raise HTTPException(status_code=401, detail="SAML Assertion is missing Conditions")
    not_before = (conditions.get("NotBefore") or "").strip()
    not_on_or_after = (conditions.get("NotOnOrAfter") or "").strip()
    if not_before and now + skew < _parse_iso_utc(not_before):
        raise HTTPException(status_code=401, detail="SAML Assertion is not yet valid")
    expiry_dt = _parse_iso_utc(scd_not_on_or_after)
    if not_on_or_after:
        cond_expiry = _parse_iso_utc(not_on_or_after)
        if now >= cond_expiry + skew:
            raise HTTPException(status_code=401, detail="SAML Assertion has expired")
        expiry_dt = max(expiry_dt, cond_expiry)

    expected_audience = cfg.resolved_saml_sp_entity_id()
    audiences = [
        (a.text or "").strip()
        for a in conditions.findall(f"{{{NS_SAML}}}AudienceRestriction/{{{NS_SAML}}}Audience")
        if (a.text or "").strip()
    ]
    if expected_audience not in audiences:
        raise HTTPException(
            status_code=401, detail="SAML AudienceRestriction does not match SP EntityID"
        )

    # Mark Assertion ID used for replay protection (until it can no longer be presented)
    replay_ttl = max(60, int((expiry_dt - now).total_seconds()) + cfg.saml_clock_skew_seconds)
    stored = await ctx.redis.set(_saml_replay_key(assertion_id), "1", nx=True, ex=replay_ttl)
    if not stored:
        raise HTTPException(status_code=401, detail="SAML Assertion replay detected")

    # 9. Extract NameID + Attributes
    name_id_el = assertion.find(f"{{{NS_SAML}}}Subject/{{{NS_SAML}}}NameID")
    subject = (name_id_el.text or "").strip() if name_id_el is not None else ""
    if not subject:
        raise HTTPException(status_code=400, detail="SAML Assertion did not provide a NameID")

    attrs = _extract_attributes(assertion)

    email: str | None = None
    for key in (cfg.saml_attribute_email, *_EMAIL_ATTR_CANDIDATES):
        if key and attrs.get(key):
            email = attrs[key][0]
            break
    if not email and "@" in subject:
        email = subject
    if not email or "@" not in email:
        raise HTTPException(
            status_code=400, detail="SAML Assertion did not provide a valid email address"
        )
    norm_email = email.strip().lower()

    display_name = ""
    for key in (cfg.saml_attribute_name, *_NAME_ATTR_CANDIDATES):
        if key and attrs.get(key):
            display_name = attrs[key][0]
            break
    if not display_name:
        display_name = norm_email.split("@", 1)[0]

    groups: list[str] = []
    for key in (cfg.saml_attribute_groups, *_GROUPS_ATTR_CANDIDATES):
        if key and attrs.get(key):
            groups = list(dict.fromkeys(attrs[key]))
            break

    allowed_domains = cfg.parsed_saml_allowed_domains()
    domain = norm_email.split("@")[-1]
    if allowed_domains and domain not in allowed_domains:
        raise HTTPException(
            status_code=403,
            detail=f"Email domain '{domain}' is not permitted for SAML SSO on this cluster",
        )
    if not saml_identity_admitted(ctx, norm_email, groups):
        raise HTTPException(
            status_code=403, detail="This SAML identity is not authorized for this cluster"
        )

    return SamlAssertionResult(
        email=norm_email,
        name=display_name,
        subject=subject,
        groups=groups,
        assertion_id=assertion_id,
    )
