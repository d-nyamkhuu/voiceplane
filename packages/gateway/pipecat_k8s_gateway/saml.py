"""Hardened SAML 2.0 Service Provider (SP) implementation with XMLDSig verification.

Security properties enforced on every SAMLResponse:
- Rejects DTD / ENTITY declarations and oversized XML before parsing (blocks XXE & Billion Laughs).
- Verifies XMLDSig signature cryptographically against the pinned IdP X.509 certificate
  (RSA-SHA256/384/512 and ECDSA-SHA256/384/512).
- Defends against XML Signature Wrapping (XSW) by extracting attributes ONLY from the exact
  XML element (Response or Assertion) whose ID matches the verified ds:Reference URI.
- Enforces Issuer, Destination, AudienceRestriction, Recipient, NotBefore/NotOnOrAfter (with
  bounded clock skew), single-use InResponseTo (via Redis getdel), and Assertion ID replay
  protection (via Redis NX key).
"""

from __future__ import annotations

import base64
import copy
import hashlib
import re
import secrets
import xml.etree.ElementTree as ET
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa, utils
from fastapi import HTTPException

from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.context import GatewayContext

NS_SAMLP = "urn:oasis:names:tc:SAML:2.0:protocol"
NS_SAML = "urn:oasis:names:tc:SAML:2.0:assertion"
NS_MD = "urn:oasis:names:tc:SAML:2.0:metadata"
NS_DS = "http://www.w3.org/2000/09/xmldsig#"

MAX_SAML_XML_BYTES = 256 * 1024
_FORBIDDEN_XML_RE = re.compile(rb"<!\s*(DOCTYPE|ENTITY)\b", re.IGNORECASE)

_DIGEST_ALGS: dict[str, Any] = {
    "http://www.w3.org/2001/04/xmlenc#sha256": hashlib.sha256,
    "http://www.w3.org/2001/04/xmldsig-more#sha384": hashlib.sha384,
    "http://www.w3.org/2001/04/xmlenc#sha512": hashlib.sha512,
    "http://www.w3.org/2000/09/xmldsig#sha1": hashlib.sha1,
}

_RSA_SIG_HASHES: dict[str, hashes.HashAlgorithm] = {
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256": hashes.SHA256(),
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha384": hashes.SHA384(),
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha512": hashes.SHA512(),
    "http://www.w3.org/2000/09/xmldsig#rsa-sha1": hashes.SHA1(),
}

_ECDSA_SIG_HASHES: dict[str, hashes.HashAlgorithm] = {
    "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha256": hashes.SHA256(),
    "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha384": hashes.SHA384(),
    "http://www.w3.org/2001/04/xmldsig-more#ecdsa-sha512": hashes.SHA512(),
}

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
    """Parse XML strictly rejecting DTDs, ENTITY declarations, and oversized payloads."""
    if len(xml_bytes) > MAX_SAML_XML_BYTES:
        raise HTTPException(status_code=400, detail="SAML XML payload exceeds maximum allowed size")
    if _FORBIDDEN_XML_RE.search(xml_bytes):
        raise HTTPException(
            status_code=400, detail="SAML XML contains forbidden DTD or ENTITY declarations"
        )
    try:
        return ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise HTTPException(status_code=400, detail=f"Malformed SAML XML: {exc}") from exc


def _canonicalize_element(elem: ET.Element) -> bytes:
    """Produce deterministic C14N bytes for an XML element via stdlib ET.canonicalize."""
    raw = ET.tostring(elem, encoding="unicode")
    canon = ET.canonicalize(raw, with_comments=False)
    return canon.encode("utf-8")


def _strip_signature_children(elem: ET.Element) -> ET.Element:
    """Return a deep copy of ``elem`` with direct ds:Signature children removed."""
    cloned = copy.deepcopy(elem)
    for child in list(cloned):
        if child.tag == f"{{{NS_DS}}}Signature":
            cloned.remove(child)
    return cloned


def _verify_signature_over_element(
    target_elem: ET.Element, sig_elem: ET.Element, cert: x509.Certificate
) -> None:
    """Cryptographically verify an enveloped ds:Signature over ``target_elem``."""
    signed_info = sig_elem.find(f"{{{NS_DS}}}SignedInfo")
    sig_val_el = sig_elem.find(f"{{{NS_DS}}}SignatureValue")
    if signed_info is None or sig_val_el is None or not (sig_val_el.text or "").strip():
        raise HTTPException(status_code=401, detail="SAML signature is missing SignedInfo or value")

    sig_method_el = signed_info.find(f"{{{NS_DS}}}SignatureMethod")
    sig_alg = (sig_method_el.get("Algorithm") or "").strip() if sig_method_el is not None else ""

    refs = signed_info.findall(f"{{{NS_DS}}}Reference")
    if len(refs) != 1:
        raise HTTPException(
            status_code=401, detail="SAML SignedInfo must contain exactly one Reference"
        )
    ref = refs[0]
    ref_uri = (ref.get("URI") or "").strip()
    target_id = (target_elem.get("ID") or "").strip()
    if ref_uri:
        if not ref_uri.startswith("#") or ref_uri[1:] != target_id:
            raise HTTPException(
                status_code=401,
                detail="SAML signature Reference URI does not match signed element ID",
            )
    elif not target_id:
        raise HTTPException(status_code=401, detail="Signed SAML element is missing an ID")

    digest_method_el = ref.find(f"{{{NS_DS}}}DigestMethod")
    digest_val_el = ref.find(f"{{{NS_DS}}}DigestValue")
    digest_alg = (
        (digest_method_el.get("Algorithm") or "").strip() if digest_method_el is not None else ""
    )
    hash_fn = _DIGEST_ALGS.get(digest_alg)
    if hash_fn is None or digest_val_el is None or not (digest_val_el.text or "").strip():
        raise HTTPException(status_code=401, detail="Unsupported or missing SAML DigestMethod")

    # 1. Verify digest of the referenced element (with ds:Signature stripped)
    stripped = _strip_signature_children(target_elem)
    canon_target = _canonicalize_element(stripped)
    computed_digest = hash_fn(canon_target).digest()
    try:
        expected_digest = base64.b64decode("".join((digest_val_el.text or "").split()))
    except Exception as exc:
        raise HTTPException(status_code=401, detail="Invalid base64 in SAML DigestValue") from exc

    if not secrets.compare_digest(computed_digest, expected_digest):
        raise HTTPException(status_code=401, detail="SAML XML digest verification failed")

    # 2. Verify cryptographic signature over canonicalized ds:SignedInfo
    canon_signed_info = _canonicalize_element(signed_info)
    try:
        sig_bytes = base64.b64decode("".join((sig_val_el.text or "").split()))
    except Exception as exc:
        raise HTTPException(
            status_code=401, detail="Invalid base64 in SAML SignatureValue"
        ) from exc

    pub_key = cert.public_key()
    try:
        if isinstance(pub_key, rsa.RSAPublicKey):
            h_alg = _RSA_SIG_HASHES.get(sig_alg)
            if h_alg is None:
                raise HTTPException(status_code=401, detail=f"Unsupported RSA algorithm: {sig_alg}")
            pub_key.verify(sig_bytes, canon_signed_info, padding.PKCS1v15(), h_alg)
        elif isinstance(pub_key, ec.EllipticCurvePublicKey):
            h_alg = _ECDSA_SIG_HASHES.get(sig_alg)
            if h_alg is None:
                raise HTTPException(
                    status_code=401, detail=f"Unsupported ECDSA algorithm: {sig_alg}"
                )
            # XMLDSig encodes ECDSA signatures as raw (r || s) big-endian integers
            half = len(sig_bytes) // 2
            if len(sig_bytes) % 2 != 0 or half == 0:
                raise InvalidSignature()
            r = int.from_bytes(sig_bytes[:half], "big")
            s = int.from_bytes(sig_bytes[half:], "big")
            der_sig = utils.encode_dss_signature(r, s)
            pub_key.verify(der_sig, canon_signed_info, ec.ECDSA(h_alg))
        else:
            raise HTTPException(status_code=401, detail="Unsupported IdP certificate key type")
    except InvalidSignature as exc:
        raise HTTPException(status_code=401, detail="Invalid SAML XML signature") from exc


def sign_saml_element(elem: ET.Element, private_key: rsa.RSAPrivateKey) -> ET.Element:
    """Attach an enveloped RSA-SHA256 XMLDSig ds:Signature to ``elem`` (must have an ID)."""
    target_id = elem.get("ID")
    if not target_id:
        raise ValueError("Element must have an ID attribute before signing")

    stripped = _strip_signature_children(elem)
    digest_b64 = base64.b64encode(hashlib.sha256(_canonicalize_element(stripped)).digest()).decode(
        "ascii"
    )

    sig = ET.Element(f"{{{NS_DS}}}Signature")
    signed_info = ET.SubElement(sig, f"{{{NS_DS}}}SignedInfo")
    ET.SubElement(
        signed_info,
        f"{{{NS_DS}}}CanonicalizationMethod",
        {"Algorithm": "http://www.w3.org/2001/10/xml-exc-c14n#"},
    )
    ET.SubElement(
        signed_info,
        f"{{{NS_DS}}}SignatureMethod",
        {"Algorithm": "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256"},
    )
    ref = ET.SubElement(signed_info, f"{{{NS_DS}}}Reference", {"URI": f"#{target_id}"})
    transforms = ET.SubElement(ref, f"{{{NS_DS}}}Transforms")
    ET.SubElement(
        transforms,
        f"{{{NS_DS}}}Transform",
        {"Algorithm": "http://www.w3.org/2000/09/xmldsig#enveloped-signature"},
    )
    ET.SubElement(
        transforms,
        f"{{{NS_DS}}}Transform",
        {"Algorithm": "http://www.w3.org/2001/10/xml-exc-c14n#"},
    )
    ET.SubElement(
        ref,
        f"{{{NS_DS}}}DigestMethod",
        {"Algorithm": "http://www.w3.org/2001/04/xmlenc#sha256"},
    )
    digest_val = ET.SubElement(ref, f"{{{NS_DS}}}DigestValue")
    digest_val.text = digest_b64

    canon_si = _canonicalize_element(signed_info)
    sig_bytes = private_key.sign(canon_si, padding.PKCS1v15(), hashes.SHA256())
    sig_val = ET.SubElement(sig, f"{{{NS_DS}}}SignatureValue")
    sig_val.text = base64.b64encode(sig_bytes).decode("ascii")

    # Insert right after Issuer if present (per SAML schema ordering), else at index 0
    insert_idx = 0
    for idx, child in enumerate(list(elem)):
        if child.tag == f"{{{NS_SAML}}}Issuer":
            insert_idx = idx + 1
            break
    elem.insert(insert_idx, sig)
    return elem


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

    await ctx.redis.set(_saml_req_key(req_id), "1", ex=600)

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


def _extract_attributes(assertion: ET.Element) -> dict[str, list[str]]:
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
    ctx: GatewayContext, saml_response_b64: str
) -> SamlAssertionResult:
    """Validate a base64-encoded SAMLResponse from the ACS HTTP-POST binding."""
    cfg = ctx.settings
    try:
        xml_bytes = base64.b64decode(saml_response_b64, validate=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="Invalid base64 SAMLResponse") from exc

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

    # 2. Check Destination (if present) matches our ACS URL
    acs_url = cfg.resolved_saml_acs_url()
    dest = (root.get("Destination") or "").strip()
    if dest and dest != acs_url:
        raise HTTPException(status_code=401, detail="SAML Response Destination mismatch")

    # 3. Verify XMLDSig signature against pinned IdP certificate (anti-XSW)
    try:
        cert = load_idp_certificate(cfg.saml_idp_x509_cert)
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=f"Invalid SAML IdP X.509 certificate configuration: {exc}"
        ) from exc

    resp_sig = root.find(f"{{{NS_DS}}}Signature")
    assertions = root.findall(f"{{{NS_SAML}}}Assertion")
    if len(assertions) != 1:
        raise HTTPException(
            status_code=401, detail="SAML Response must contain exactly one Assertion"
        )
    assertion = assertions[0]
    assertion_sig = assertion.find(f"{{{NS_DS}}}Signature")

    if resp_sig is not None:
        _verify_signature_over_element(root, resp_sig, cert)
    elif assertion_sig is not None:
        _verify_signature_over_element(assertion, assertion_sig, cert)
    else:
        raise HTTPException(
            status_code=401, detail="SAML Response/Assertion is not cryptographically signed"
        )

    # 4. Verify Issuer matches configured IdP EntityID
    issuer_el = assertion.find(f"{{{NS_SAML}}}Issuer")
    if issuer_el is None:
        issuer_el = root.find(f"{{{NS_SAML}}}Issuer")
    issuer = (issuer_el.text or "").strip() if issuer_el is not None else ""
    if not issuer or issuer != cfg.saml_idp_entity_id.strip():
        raise HTTPException(status_code=401, detail="SAML Issuer does not match configured IdP")

    # 5. Verify InResponseTo (if present) against single-use Redis key
    in_response_to = (root.get("InResponseTo") or "").strip()
    if in_response_to:
        consumed = await ctx.redis.getdel(_saml_req_key(in_response_to))
        if not consumed:
            raise HTTPException(
                status_code=401, detail="SAML InResponseTo is unknown, expired, or already used"
            )

    # 6. Verify Assertion ID replay protection
    assertion_id = (assertion.get("ID") or "").strip()
    if not assertion_id:
        raise HTTPException(status_code=401, detail="SAML Assertion is missing an ID")

    now = datetime.now(UTC)
    skew = timedelta(seconds=max(0, cfg.saml_clock_skew_seconds))

    # 7. Verify SubjectConfirmationData (Recipient, NotOnOrAfter, InResponseTo)
    scd = assertion.find(
        f"{{{NS_SAML}}}Subject/{{{NS_SAML}}}SubjectConfirmation/{{{NS_SAML}}}SubjectConfirmationData"
    )
    if scd is not None:
        recipient = (scd.get("Recipient") or "").strip()
        if recipient and recipient != acs_url:
            raise HTTPException(status_code=401, detail="SAML Recipient does not match ACS URL")
        scd_not_on_or_after = (scd.get("NotOnOrAfter") or "").strip()
        if scd_not_on_or_after and now >= _parse_iso_utc(scd_not_on_or_after) + skew:
            raise HTTPException(status_code=401, detail="SAML SubjectConfirmation has expired")
        scd_irt = (scd.get("InResponseTo") or "").strip()
        if scd_irt and in_response_to and scd_irt != in_response_to:
            raise HTTPException(status_code=401, detail="SAML InResponseTo mismatch")

    # 8. Verify Conditions (NotBefore, NotOnOrAfter, AudienceRestriction)
    conditions = assertion.find(f"{{{NS_SAML}}}Conditions")
    if conditions is None:
        raise HTTPException(status_code=401, detail="SAML Assertion is missing Conditions")
    not_before = (conditions.get("NotBefore") or "").strip()
    not_on_or_after = (conditions.get("NotOnOrAfter") or "").strip()
    if not_before and now + skew < _parse_iso_utc(not_before):
        raise HTTPException(status_code=401, detail="SAML Assertion is not yet valid")
    expiry_dt: datetime | None = None
    if not_on_or_after:
        expiry_dt = _parse_iso_utc(not_on_or_after)
        if now >= expiry_dt + skew:
            raise HTTPException(status_code=401, detail="SAML Assertion has expired")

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

    # Mark Assertion ID used for replay protection
    replay_ttl = 600
    if expiry_dt is not None:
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
