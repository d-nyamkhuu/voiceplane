"""End-to-end integration tests for Enterprise Parity features:
- Revision History, 1-Click Rollback & Canary Traffic Splitting
- Organization Usage Quotas (maxAgents, concurrent/monthly sessions, monthly minutes)
- SAML 2.0 SP SSO (Metadata, AuthnRequest, RSA-SHA256 XMLDSig, XSW/XXE/Replay/Expiry hardening)
- SCIM 2.0 Automated Provisioning & Instant Deprovisioning (/scim/v2/*)
"""

from __future__ import annotations

import base64
import contextlib
import datetime as dt
import json
import xml.etree.ElementTree as ET
import zlib
from urllib.parse import parse_qs, urlparse

import fakeredis.aioredis
import httpx
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from lxml import etree as LET
from pipecat_k8s_common.constants import PodState
from pipecat_k8s_common.crd import PipecatAgentSpec, PoolCounts, compute_revision
from pipecat_k8s_common.models import AgentResponse
from pipecat_k8s_common.state import agent_revision_key, pod_meta_key, warm_pool_key
from pipecat_k8s_gateway.config import GatewaySettings
from pipecat_k8s_gateway.db import SessionStore
from pipecat_k8s_gateway.k8s_client import K8sControlPlane
from pipecat_k8s_gateway.main import create_gateway_app
from pipecat_k8s_gateway.saml import NS_SAML, NS_SAMLP
from signxml import XMLSigner, methods


class _EnterpriseFakeK8s(K8sControlPlane):
    """In-memory K8s client supporting CRDs, per-agent & canary bot.py ConfigMaps, and pods."""

    def __init__(self) -> None:
        super().__init__(default_namespace="pipecat-agents")
        self.connected = True
        self.agents: dict[tuple[str, str], AgentResponse] = {}
        self.configmaps: dict[tuple[str, str], str] = {}
        self.patched_pods: list[tuple[str, str, PodState, str | None]] = []

    async def ensure_namespace(self, name: str) -> None:
        return None

    async def ensure_tenant_isolation(self, namespace: str, settings: GatewaySettings) -> None:
        return None

    async def list_agents(self, namespace: str | None = None) -> list[AgentResponse]:
        ns = namespace or self.default_namespace
        if ns == "*":
            return list(self.agents.values())
        return [a for (a_ns, _), a in self.agents.items() if a_ns == ns]

    async def get_agent(self, name: str, namespace: str | None = None) -> AgentResponse | None:
        ns = namespace or self.default_namespace
        return self.agents.get((ns, name))

    async def upsert_agent(
        self, name: str, spec: PipecatAgentSpec, namespace: str | None = None
    ) -> AgentResponse:
        ns = namespace or self.default_namespace
        resp = AgentResponse(
            name=name,
            namespace=ns,
            revision=compute_revision(spec),
            phase="Ready",
            spec=spec,
            counts=PoolCounts(),
        )
        self.agents[(ns, name)] = resp
        return resp

    async def delete_agent(self, name: str, namespace: str | None = None) -> bool:
        ns = namespace or self.default_namespace
        return self.agents.pop((ns, name), None) is not None

    async def get_agent_uid(self, name: str, namespace: str | None = None) -> str | None:
        return f"uid-{name}"

    async def attach_code_configmap_owner(
        self,
        agent_name: str,
        owner_uid: str,
        namespace: str | None = None,
        cm_name_override: str | None = None,
    ) -> None:
        return None

    async def upsert_agent_code_configmap(
        self,
        agent_name: str,
        code: str,
        namespace: str | None = None,
        owner_uid: str | None = None,
        cm_name_override: str | None = None,
    ) -> str:
        ns = namespace or self.default_namespace
        cm_name = cm_name_override or self.code_configmap_name(agent_name)
        self.configmaps[(ns, cm_name)] = code
        return cm_name

    async def get_agent_code(
        self,
        agent_name: str,
        namespace: str | None = None,
        cm_name_override: str | None = None,
    ) -> tuple[str, str] | None:
        ns = namespace or self.default_namespace
        cm_name = cm_name_override or self.code_configmap_name(agent_name)
        code = self.configmaps.get((ns, cm_name))
        return (cm_name, code) if code is not None else None

    async def delete_agent_code_configmap(
        self,
        agent_name: str,
        namespace: str | None = None,
        cm_name_override: str | None = None,
    ) -> bool:
        ns = namespace or self.default_namespace
        cm_name = cm_name_override or self.code_configmap_name(agent_name)
        return self.configmaps.pop((ns, cm_name), None) is not None

    async def patch_pod_state(
        self,
        pod_name: str,
        state: PodState,
        namespace: str | None = None,
        session_id: str | None = None,
        cooldown_until: float | None = None,
    ) -> None:
        ns = namespace or self.default_namespace
        self.patched_pods.append((ns, pod_name, state, session_id))

    async def list_pods(self, agent_name: str | None = None, namespace: str | None = None):
        return []


def _generate_idp_keypair() -> tuple[rsa.RSAPrivateKey, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp.example.com")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    return key, pem


_EXC_C14N = "http://www.w3.org/2001/10/xml-exc-c14n#"


def _sign_element(elem: ET.Element, key: rsa.RSAPrivateKey, cert_pem: str) -> LET._Element:
    """Sign ``elem`` as an IdP does: enveloped RSA-SHA256 over exclusive C14N (via signxml)."""
    lxml_elem = LET.fromstring(ET.tostring(elem))
    signer = XMLSigner(method=methods.enveloped, c14n_algorithm=_EXC_C14N)
    return signer.sign(lxml_elem, key=key, cert=cert_pem, reference_uri=elem.get("ID"))


def _build_signed_saml_response(
    *,
    idp_key: rsa.RSAPrivateKey,
    idp_cert_pem: str,
    idp_entity_id: str,
    sp_entity_id: str,
    acs_url: str,
    in_response_to: str | None,
    email: str,
    name: str,
    subject: str,
    groups: list[str],
    assertion_id: str = "_assert_001",
    not_on_or_after_delta: dt.timedelta = dt.timedelta(minutes=5),
    sign_assertion: bool = True,
    tamper_after_sign: bool = False,
) -> str:
    now = dt.datetime.now(dt.UTC)
    issue_instant = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    not_before = (now - dt.timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    not_on_or_after = (now + not_on_or_after_delta).strftime("%Y-%m-%dT%H:%M:%SZ")

    resp_attrs = {
        "ID": f"_resp_{assertion_id}",
        "Version": "2.0",
        "IssueInstant": issue_instant,
        "Destination": acs_url,
    }
    if in_response_to:
        resp_attrs["InResponseTo"] = in_response_to
    resp = ET.Element(f"{{{NS_SAMLP}}}Response", resp_attrs)
    ET.SubElement(resp, f"{{{NS_SAML}}}Issuer").text = idp_entity_id
    status = ET.SubElement(resp, f"{{{NS_SAMLP}}}Status")
    ET.SubElement(
        status,
        f"{{{NS_SAMLP}}}StatusCode",
        {"Value": "urn:oasis:names:tc:SAML:2.0:status:Success"},
    )

    assertion = ET.SubElement(
        resp,
        f"{{{NS_SAML}}}Assertion",
        {"ID": assertion_id, "Version": "2.0", "IssueInstant": issue_instant},
    )
    ET.SubElement(assertion, f"{{{NS_SAML}}}Issuer").text = idp_entity_id
    subj = ET.SubElement(assertion, f"{{{NS_SAML}}}Subject")
    name_id = ET.SubElement(subj, f"{{{NS_SAML}}}NameID")
    name_id.text = subject
    sc = ET.SubElement(
        subj,
        f"{{{NS_SAML}}}SubjectConfirmation",
        {"Method": "urn:oasis:names:tc:SAML:2.0:cm:bearer"},
    )
    scd_attrs = {"Recipient": acs_url, "NotOnOrAfter": not_on_or_after}
    if in_response_to:
        scd_attrs["InResponseTo"] = in_response_to
    ET.SubElement(sc, f"{{{NS_SAML}}}SubjectConfirmationData", scd_attrs)

    cond = ET.SubElement(
        assertion,
        f"{{{NS_SAML}}}Conditions",
        {"NotBefore": not_before, "NotOnOrAfter": not_on_or_after},
    )
    aud_rest = ET.SubElement(cond, f"{{{NS_SAML}}}AudienceRestriction")
    ET.SubElement(aud_rest, f"{{{NS_SAML}}}Audience").text = sp_entity_id

    attr_stmt = ET.SubElement(assertion, f"{{{NS_SAML}}}AttributeStatement")
    for k, vals in [("email", [email]), ("name", [name]), ("groups", groups)]:
        attr = ET.SubElement(attr_stmt, f"{{{NS_SAML}}}Attribute", {"Name": k})
        for v in vals:
            ET.SubElement(attr, f"{{{NS_SAML}}}AttributeValue").text = v

    if sign_assertion:
        signed_assertion = _sign_element(assertion, idp_key, idp_cert_pem)
        resp.remove(assertion)
        lxml_resp = LET.fromstring(ET.tostring(resp))
        lxml_resp.append(signed_assertion)
    else:
        lxml_resp = _sign_element(resp, idp_key, idp_cert_pem)
    xml_bytes = LET.tostring(lxml_resp)

    if tamper_after_sign:
        xml_bytes = xml_bytes.replace(subject.encode(), b"attacker@evil.example")

    return base64.b64encode(xml_bytes).decode("ascii")


async def _start_saml_login(client: httpx.AsyncClient) -> str:
    """SP-initiated sign-in from ``client``'s browser; returns the AuthnRequest ID."""
    init = await client.get("/auth/saml/login")
    assert init.status_code == 302
    req_b64 = parse_qs(urlparse(init.headers["location"]).query)["SAMLRequest"][0]
    req_id = ET.fromstring(zlib.decompress(base64.b64decode(req_b64), -15)).get("ID")
    assert req_id and req_id.startswith("_pipecat_")
    return req_id


async def _register_warm_pod(
    redis: fakeredis.aioredis.FakeRedis,
    ns: str,
    agent: str,
    rev: str,
    pod_name: str,
    pod_ip: str = "10.1.0.5",
) -> None:
    meta = json.dumps(
        {
            "podName": pod_name,
            "namespace": ns,
            "agentName": agent,
            "revision": rev,
            "podIp": pod_ip,
            "runnerPort": 8080,
        }
    )
    await redis.set(pod_meta_key(ns, pod_name), meta)
    await redis.sadd(warm_pool_key(ns, agent, rev), pod_name)


@pytest.mark.asyncio
async def test_revisions_rollback_canary_and_org_quotas(tmp_path, monkeypatch) -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = _EnterpriseFakeK8s()
    # Use a real file SQLite DB so Alembic migrations 0001 + 0002 run end-to-end!
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'enterprise.db'}")
    settings = GatewaySettings(
        auth_mode="enforced",
        jwt_secret="enterprise-jwt-secret-32-chars-minimum",
        session_token_secret="enterprise-sess-secret-32-chars-min",
        internal_auth_secret="enterprise-int-secret-32-chars-min",
        livekit_api_key="lk-key-enterprise",
        livekit_api_secret="enterprise-lk-secret-32-chars-minimum",
        admin_email="admin@enterprise.local",
        admin_password="SuperSecureAdminPassword123!",
        cookie_secure=False,
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=k8s, session_store=store
    )

    # Mock runner /activate so /start completes cleanly without a real pod network call
    async def _fake_activate(ctx, claimed, activate_req):
        return None

    monkeypatch.setattr("pipecat_k8s_gateway.routes.public._activate_claimed_pod", _fake_activate)

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            login = await client.post(
                "/auth/login",
                json={
                    "email": "admin@enterprise.local",
                    "password": "SuperSecureAdminPassword123!",
                },
            )
            assert login.status_code == 200

            # 1. Deploy v1 with inline bot.py
            bot_v1 = "async def bot(runner_args):\n    print('v1')\n"
            r1 = await client.post(
                "/v1/agents",
                json={
                    "name": "voice-bot",
                    "spec": {
                        "image": "repo/voice-bot:v1",
                        "transports": {"default": "websocket"},
                    },
                    "botCode": bot_v1,
                    "note": "Initial v1 deploy",
                },
            )
            assert r1.status_code == 200
            rev_v1 = r1.json()["revision"]

            # 2. Deploy v2 with updated inline bot.py & image
            bot_v2 = "async def bot(runner_args):\n    print('v2')\n"
            r2 = await client.post(
                "/v1/agents",
                json={
                    "name": "voice-bot",
                    "spec": {
                        "image": "repo/voice-bot:v2",
                        "transports": {"default": "websocket"},
                    },
                    "botCode": bot_v2,
                    "note": "Upgrade to v2",
                },
            )
            assert r2.status_code == 200
            rev_v2 = r2.json()["revision"]
            assert rev_v2 != rev_v1

            revs = (await client.get("/v1/agents/voice-bot/revisions")).json()
            assert len(revs) == 2
            assert revs[0]["revision"] == rev_v2
            assert revs[0]["isCurrent"] is True
            assert revs[0]["hasBotCode"] is True
            assert revs[1]["revision"] == rev_v1
            assert revs[1]["isCurrent"] is False

            # 3. Configure 50% Canary targeting rev_v1 alongside stable rev_v2
            can_res = await client.put(
                "/v1/agents/voice-bot/canary",
                json={"weight": 50, "revision": rev_v1, "note": "Canary test"},
            )
            assert can_res.status_code == 200
            assert can_res.json()["spec"]["canary"]["revision"] == rev_v1
            assert can_res.json()["spec"]["canary"]["weight"] == 50
            # Canary bot.py lives in dedicated canary ConfigMap without clobbering stable!
            assert k8s.configmaps[("pipecat-agents", "pipecat-code-voice-bot")] == bot_v2
            assert k8s.configmaps[("pipecat-agents", "pipecat-code-voice-bot-canary")] == bot_v1

            # Register one warm pod per track and test deterministic routing via X-Pipecat-Canary
            await redis.set(agent_revision_key("pipecat-agents", "voice-bot"), rev_v2)
            await _register_warm_pod(redis, "pipecat-agents", "voice-bot", rev_v2, "pod-stable-1")
            await _register_warm_pod(redis, "pipecat-agents", "voice-bot", rev_v1, "pod-canary-1")

            s_canary = await client.post(
                "/v1/public/voice-bot/start",
                json={"transport": "websocket"},
                headers={"X-Pipecat-Canary": "always"},
            )
            assert s_canary.status_code == 200
            assert s_canary.json()["releaseTrack"] == "canary"
            assert s_canary.json()["revision"] == rev_v1
            assert s_canary.json()["podName"] == "pod-canary-1"

            s_stable = await client.post(
                "/v1/public/voice-bot/start",
                json={"transport": "websocket"},
                headers={"X-Pipecat-Canary": "never"},
            )
            assert s_stable.status_code == 200
            assert s_stable.json()["releaseTrack"] == "stable"
            assert s_stable.json()["revision"] == rev_v2
            assert s_stable.json()["podName"] == "pod-stable-1"

            # Verify side-by-side canary telemetry
            can_status = (await client.get("/v1/agents/voice-bot/canary")).json()
            assert can_status["active"] is True
            assert can_status["stableMetrics"]["totalSessions"] == 1
            assert can_status["canaryMetrics"]["totalSessions"] == 1

            # 4. Promote canary (rev_v1) to 100% stable -> restores bot_v1 into stable ConfigMap
            promo = await client.post("/v1/agents/voice-bot/canary/promote")
            assert promo.status_code == 200
            assert promo.json()["spec"].get("canary") is None
            assert promo.json()["spec"]["image"] == "repo/voice-bot:v1"
            assert k8s.configmaps[("pipecat-agents", "pipecat-code-voice-bot")] == bot_v1
            assert ("pipecat-agents", "pipecat-code-voice-bot-canary") not in k8s.configmaps

            # 5. 1-Click Rollback back to rev_v2
            rb = await client.post(
                "/v1/agents/voice-bot/rollback",
                json={"revision": rev_v2, "note": "Restore v2 after test"},
            )
            assert rb.status_code == 200
            assert rb.json()["spec"]["image"] == "repo/voice-bot:v2"
            assert k8s.configmaps[("pipecat-agents", "pipecat-code-voice-bot")] == bot_v2
            revs_after = (await client.get("/v1/agents/voice-bot/revisions")).json()
            assert revs_after[0]["isRollback"] is True
            assert revs_after[0]["revision"] == rev_v2

            # 6. Organization Usage Quotas enforcement
            q_put = await client.put(
                "/v1/quotas/pipecat-agents",
                json={
                    "maxConcurrentSessions": 2,
                    "maxMonthlyMinutes": 100,
                    "maxMonthlySessions": 5,
                    "maxAgents": 1,
                },
            )
            assert q_put.status_code == 200
            q_data = q_put.json()
            assert q_data["maxAgents"] == 1
            assert q_data["usage"]["activeSessions"] == 2
            assert q_data["usage"]["agentCount"] == 1

            # Creating a 2nd agent must fail with 429
            blocked_agent = await client.post(
                "/v1/agents",
                json={"name": "second-bot", "spec": {"image": "repo/voice-bot:v1"}},
            )
            assert blocked_agent.status_code == 429
            assert "agent quota" in blocked_agent.json()["detail"].lower()

            # Starting a 3rd concurrent session while 2 are active -> 429 + X-Quota headers
            await _register_warm_pod(redis, "pipecat-agents", "voice-bot", rev_v2, "pod-extra-1")
            blocked_sess = await client.post(
                "/v1/public/voice-bot/start",
                json={"transport": "websocket"},
            )
            assert blocked_sess.status_code == 429
            assert blocked_sess.headers.get("x-quota-type") == "maxConcurrentSessions"

            # List quotas endpoint returns our default namespace with live usage
            q_list = (await client.get("/v1/quotas")).json()
            assert any(item["namespace"] == "pipecat-agents" for item in q_list)


@pytest.mark.asyncio
async def test_saml_sso_and_scim_provisioning_end_to_end(tmp_path) -> None:
    idp_key, idp_cert_pem = _generate_idp_keypair()
    rogue_key, rogue_cert_pem = _generate_idp_keypair()

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    k8s = _EnterpriseFakeK8s()
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'saml_scim.db'}")
    settings = GatewaySettings(
        auth_mode="enforced",
        gateway_public_url="http://test",
        jwt_secret="saml-scim-jwt-secret-32-chars-minimum",
        session_token_secret="saml-scim-sess-secret-32-chars-min",
        internal_auth_secret="saml-scim-int-secret-32-chars-min",
        livekit_api_key="lk-key-saml",
        livekit_api_secret="saml-scim-lk-secret-32-chars-minimum",
        admin_email="admin@corp.example",
        admin_password="SuperSecureAdminPassword123!",
        cookie_secure=False,
        saml_enabled=True,
        saml_provider_name="Okta Corp",
        saml_idp_entity_id="https://idp.example.com/saml",
        saml_idp_sso_url="https://idp.example.com/sso",
        saml_idp_x509_cert=idp_cert_pem,
        saml_allowed_domains="corp.example",
        saml_group_role_map_json=json.dumps({"voice-admins": "admin", "voice-ops": "operator"}),
        saml_group_namespace_map_json=json.dumps({"voice-admins": ["pipecat-sales"]}),
        scim_enabled=True,
        dashboard_dist_dir=str(tmp_path / "no-dist"),
    )
    app = create_gateway_app(
        settings=settings, redis_client=redis, k8s_client=k8s, session_store=store
    )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", follow_redirects=False
        ) as client:
            # 1. Auth config advertises SAML & SCIM metadata
            cfg = (await client.get("/auth/config")).json()
            assert cfg["samlEnabled"] is True
            assert cfg["samlProviderName"] == "Okta Corp"
            assert cfg["samlLoginUrl"] == "/auth/saml/login"
            assert cfg["scimEnabled"] is True

            # 2. SP Metadata XML is valid and references our ACS URL
            md_resp = await client.get("/auth/saml/metadata")
            assert md_resp.status_code == 200
            assert "application/samlmetadata+xml" in md_resp.headers["content-type"]
            assert "http://test/auth/saml/acs" in md_resp.text

            # 3. Admin signs in and generates a SCIM bearer token
            login = await client.post(
                "/auth/login",
                json={"email": "admin@corp.example", "password": "SuperSecureAdminPassword123!"},
            )
            assert login.status_code == 200

            tok_resp = await client.post(
                "/v1/admin/scim-tokens", json={"name": "Okta SCIM", "expiresInDays": 90}
            )
            assert tok_resp.status_code == 200
            scim_token = tok_resp.json()["token"]
            assert scim_token.startswith("scim_")
            scim_hdrs = {"Authorization": f"Bearer {scim_token}"}

            # Unauthenticated SCIM call -> 401 application/scim+json
            unauth_scim = await client.get("/scim/v2/Users")
            assert unauth_scim.status_code == 401
            assert "application/scim+json" in unauth_scim.headers["content-type"]

            # 4. SCIM ServiceProviderConfig & User provisioning
            sp_cfg = await client.get("/scim/v2/ServiceProviderConfig", headers=scim_hdrs)
            assert sp_cfg.status_code == 200
            assert sp_cfg.json()["patch"]["supported"] is True

            scim_create = await client.post(
                "/scim/v2/Users",
                headers=scim_hdrs,
                json={
                    "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
                    "userName": "alice@corp.example",
                    "externalId": "okta-u-42",
                    "displayName": "Alice Engineer",
                    "active": True,
                    "roles": [{"value": "operator"}],
                    "entitlements": [{"value": "pipecat-agents", "type": "namespace"}],
                },
            )
            assert scim_create.status_code == 201
            alice_id = scim_create.json()["id"]

            # SCIM Filter query by externalId & userName
            flt = await client.get(
                '/scim/v2/Users?filter=externalId eq "okta-u-42"', headers=scim_hdrs
            )
            assert flt.status_code == 200
            assert flt.json()["totalResults"] == 1
            assert flt.json()["Resources"][0]["userName"] == "alice@corp.example"

            # 5. SAML Login flow: Alice (pre-provisioned by SCIM) signs in via signed SAML Assertion
            alice_client = httpx.AsyncClient(
                transport=transport, base_url="http://test", follow_redirects=False
            )
            req_id = await _start_saml_login(alice_client)

            # A response for Alice's request, replayed from another browser, is refused (A3).
            other_browser_saml = _build_signed_saml_response(
                idp_key=idp_key,
                idp_cert_pem=idp_cert_pem,
                idp_entity_id="https://idp.example.com/saml",
                sp_entity_id="http://test/auth/saml/metadata",
                acs_url="http://test/auth/saml/acs",
                in_response_to=req_id,
                email="alice@corp.example",
                name="Alice Engineer",
                subject="saml-sub-alice-42",
                groups=["voice-admins"],
                assertion_id="_assert_alice_other_browser",
            )
            async with httpx.AsyncClient(
                transport=transport, base_url="http://test", follow_redirects=False
            ) as attacker_browser:
                r_other = await attacker_browser.post(
                    "/auth/saml/acs", data={"SAMLResponse": other_browser_saml}
                )
                assert r_other.status_code == 401

            valid_saml = _build_signed_saml_response(
                idp_key=idp_key,
                idp_cert_pem=idp_cert_pem,
                idp_entity_id="https://idp.example.com/saml",
                sp_entity_id="http://test/auth/saml/metadata",
                acs_url="http://test/auth/saml/acs",
                in_response_to=req_id,
                email="alice@corp.example",
                name="Alice Engineer",
                subject="saml-sub-alice-42",
                groups=["voice-admins"],
                assertion_id="_assert_alice_1",
            )
            # Alice's own browser completes the sign-in it started.
            async with contextlib.aclosing(alice_client):
                acs_ok = await alice_client.post(
                    "/auth/saml/acs",
                    data={"SAMLResponse": valid_saml, "RelayState": "/agents"},
                )
                assert acs_ok.status_code == 302
                assert acs_ok.headers["location"] == "/agents"

                me = await alice_client.get("/auth/me")
                assert me.status_code == 200
                assert me.json()["user"]["email"] == "alice@corp.example"
                assert me.json()["user"]["role"] == "admin"
                assert me.json()["user"]["allowedNamespaces"] == ["pipecat-sales"]

                # Replay of the exact same SAMLResponse MUST be rejected (401)
                replay = await alice_client.post(
                    "/auth/saml/acs",
                    data={"SAMLResponse": valid_saml},
                )
                assert replay.status_code == 401

                # 6. SCIM PatchOp deprovisioning (active=false) invalidates Alice's JWT immediately!
                patch_disable = await client.patch(
                    f"/scim/v2/Users/{alice_id}",
                    headers=scim_hdrs,
                    json={
                        "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
                        "Operations": [{"op": "replace", "path": "active", "value": False}],
                    },
                )
                assert patch_disable.status_code == 200
                assert patch_disable.json()["active"] is False

                me_after_deprov = await alice_client.get("/auth/me")
                assert me_after_deprov.status_code == 401

            # 7. SAML Security Hardening Negative Tests
            # 7a. Tampered XML after signing -> 401
            req_tampered = await _start_saml_login(client)
            tampered = _build_signed_saml_response(
                idp_key=idp_key,
                idp_cert_pem=idp_cert_pem,
                idp_entity_id="https://idp.example.com/saml",
                sp_entity_id="http://test/auth/saml/metadata",
                acs_url="http://test/auth/saml/acs",
                in_response_to=req_tampered,
                email="bob@corp.example",
                name="Bob",
                subject="saml-bob",
                groups=["voice-ops"],
                assertion_id="_assert_tampered",
                tamper_after_sign=True,
            )
            r_tampered = await client.post("/auth/saml/acs", data={"SAMLResponse": tampered})
            assert r_tampered.status_code == 401

            # 7b. Wrong signing key -> 401
            req_forged = await _start_saml_login(client)
            forged = _build_signed_saml_response(
                idp_key=rogue_key,
                idp_cert_pem=rogue_cert_pem,
                idp_entity_id="https://idp.example.com/saml",
                sp_entity_id="http://test/auth/saml/metadata",
                acs_url="http://test/auth/saml/acs",
                in_response_to=req_forged,
                email="bob@corp.example",
                name="Bob",
                subject="saml-bob",
                groups=["voice-ops"],
                assertion_id="_assert_forged",
            )
            r_forged = await client.post("/auth/saml/acs", data={"SAMLResponse": forged})
            assert r_forged.status_code == 401

            # 7c. Expired assertion -> 401
            req_expired = await _start_saml_login(client)
            expired = _build_signed_saml_response(
                idp_key=idp_key,
                idp_cert_pem=idp_cert_pem,
                idp_entity_id="https://idp.example.com/saml",
                sp_entity_id="http://test/auth/saml/metadata",
                acs_url="http://test/auth/saml/acs",
                in_response_to=req_expired,
                email="bob@corp.example",
                name="Bob",
                subject="saml-bob",
                groups=["voice-ops"],
                assertion_id="_assert_expired",
                not_on_or_after_delta=dt.timedelta(minutes=-10),
            )
            r_expired = await client.post("/auth/saml/acs", data={"SAMLResponse": expired})
            assert r_expired.status_code == 401

            # 7d. XXE DOCTYPE declaration -> 400
            xxe_payload = base64.b64encode(
                b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><samlp:Response/>'
            ).decode("ascii")
            r_xxe = await client.post("/auth/saml/acs", data={"SAMLResponse": xxe_payload})
            assert r_xxe.status_code == 400

            # 7e. SAML cannot hijack existing local admin@corp.example account -> 409
            req_hijack = await _start_saml_login(client)
            hijack = _build_signed_saml_response(
                idp_key=idp_key,
                idp_cert_pem=idp_cert_pem,
                idp_entity_id="https://idp.example.com/saml",
                sp_entity_id="http://test/auth/saml/metadata",
                acs_url="http://test/auth/saml/acs",
                in_response_to=req_hijack,
                email="admin@corp.example",
                name="Fake Admin",
                subject="saml-attacker",
                groups=["voice-admins"],
                assertion_id="_assert_hijack",
            )
            r_hijack = await client.post("/auth/saml/acs", data={"SAMLResponse": hijack})
            assert r_hijack.status_code == 409

            # 8. SCIM delete user + revoke SCIM token
            del_resp = await client.delete(f"/scim/v2/Users/{alice_id}", headers=scim_hdrs)
            assert del_resp.status_code == 204
            rev_tok = await client.delete(f"/v1/admin/scim-tokens/{tok_resp.json()['id']}")
            assert rev_tok.status_code == 200
            assert rev_tok.json()["isRevoked"] is True
            assert (await client.get("/scim/v2/Users", headers=scim_hdrs)).status_code == 401
