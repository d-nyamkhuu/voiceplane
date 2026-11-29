"""Real Valkey 8.1 integration tests (testcontainers, zero fakeredis).

Exercises production Lua scripts, ACL authentication, atomic rate limiting,
JWT/session revocation TTLs, SAML GETDEL + SET NX replay caches, and concurrent
warm-pool claim / Pub/Sub cold-start races against a real ``valkey/valkey:8.1-alpine``
container.

Overrides:
- ``VOICEPLANE_TEST_VALKEY_URL``: point at an existing Valkey/Redis server instead of
  starting a container (e.g. ``redis://voiceplane:pass@127.0.0.1:6379/0``).
- ``VOICEPLANE_REQUIRE_VALKEY=1``: turn "Docker unavailable" into a hard test failure.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import datetime as dt
import os
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import redis.asyncio as aioredis
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi import HTTPException
from lxml import etree as LET
from redis.exceptions import AuthenticationError
from signxml import XMLSigner, methods
from voiceplane_common.constants import PodState, ReusePolicy
from voiceplane_common.crd import ScalingSpec, VoiceAgentSpec
from voiceplane_common.models import PodSummary
from voiceplane_common.state import (
    agent_active_set_key,
    pod_owner_key,
    warm_pool_key,
)
from voiceplane_gateway import saml
from voiceplane_gateway.auth_service import (
    _revoked_jwt_key,
    _sessions_revoked_key,
    mint_user_jwt,
    revoke_user_jwt,
    revoke_user_sessions,
)
from voiceplane_gateway.config import GatewaySettings
from voiceplane_gateway.db import SessionStore
from voiceplane_gateway.main import create_gateway_app
from voiceplane_gateway.pool_manager import PoolManager, PoolSaturatedError
from voiceplane_gateway.rate_limit import enforce_rate_limit
from voiceplane_operator.redis_sync import OperatorRedisSync

pytestmark = [pytest.mark.valkey]

_VALKEY_IMAGE = "valkey/valkey:8.1-alpine"
_ACL_USER = "voiceplane"
_ACL_PASS = "vp-test-acl-pass-0123456789"
_DEFAULT_PASS = "vp-default-pass-0123456789"


def _wait_for_valkey(host: str, port: int, password: str, timeout: float = 20.0) -> None:
    import socket

    deadline = time.monotonic() + timeout
    last_err: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=1.0) as sock:
                sock.settimeout(2.0)
                cmd = f"*2\r\n$4\r\nAUTH\r\n${len(password)}\r\n{password}\r\n".encode()
                sock.sendall(cmd)
                resp = sock.recv(64)
                if resp.startswith(b"+OK"):
                    return
                last_err = RuntimeError(f"Unexpected AUTH response: {resp!r}")
        except Exception as exc:
            last_err = exc
        time.sleep(0.15)
    raise RuntimeError(f"Valkey at {host}:{port} never became ready: {last_err}")


@pytest.fixture(scope="session")
def valkey_server_url() -> Iterator[str]:
    explicit = os.environ.get("VOICEPLANE_TEST_VALKEY_URL", "").strip()
    if explicit:
        yield explicit
        return
    try:
        from testcontainers.core.container import DockerContainer

        container = (
            DockerContainer(_VALKEY_IMAGE)
            .with_exposed_ports(6379)
            .with_command(f"valkey-server --requirepass {_DEFAULT_PASS} --save '' --appendonly no")
        )
        container.start()
    except Exception as exc:
        if os.environ.get("VOICEPLANE_REQUIRE_VALKEY") == "1":
            pytest.fail(f"Valkey test container could not start: {exc}")
        pytest.skip(f"Valkey test container unavailable: {exc}")

    try:
        host = container.get_container_host_ip()
        port = int(container.get_exposed_port(6379))
        _wait_for_valkey(host, port, _DEFAULT_PASS)

        # Configure a dedicated ACL user matching the Helm chart's non-default ACL model.
        async def _setup_acl() -> None:
            admin = aioredis.from_url(
                f"redis://:{_DEFAULT_PASS}@{host}:{port}/0", decode_responses=True
            )
            try:
                await admin.execute_command(
                    "ACL",
                    "SETUSER",
                    _ACL_USER,
                    "on",
                    f">{_ACL_PASS}",
                    "~*",
                    "&*",
                    "+@all",
                    "-FLUSHALL",
                    "-SHUTDOWN",
                )
            finally:
                await admin.aclose()

        asyncio.run(_setup_acl())
        yield f"redis://{_ACL_USER}:{_ACL_PASS}@{host}:{port}/0"
    finally:
        container.stop()


@pytest.fixture
async def real_valkey(valkey_server_url: str) -> AsyncIterator[aioredis.Redis]:
    """Connected ``redis.asyncio.Redis`` client against real Valkey, flushed per test."""
    client: aioredis.Redis = aioredis.from_url(valkey_server_url, decode_responses=True)
    await client.flushdb()
    try:
        yield client
    finally:
        with contextlib.suppress(Exception):
            await client.flushdb()
        await client.aclose()


# ---------------------------------------------------------------------------
# 1. ACL authentication & command restrictions
# ---------------------------------------------------------------------------


async def test_valkey_acl_enforces_credentials(valkey_server_url: str) -> None:
    if os.environ.get("VOICEPLANE_TEST_VALKEY_URL"):
        pytest.skip("ACL credential rejection test applies to managed testcontainer")

    # Wrong password must fail with AuthenticationError
    bad_url = valkey_server_url.replace(_ACL_PASS, "wrong-password-999")
    bad_client: aioredis.Redis = aioredis.from_url(bad_url, decode_responses=True)
    try:
        with pytest.raises(AuthenticationError):
            await bad_client.ping()
    finally:
        await bad_client.aclose()

    # Valid ACL user succeeds and runs PING + SET/GET
    good_client: aioredis.Redis = aioredis.from_url(valkey_server_url, decode_responses=True)
    try:
        assert await good_client.ping() is True
        await good_client.set("voiceplane:acl:smoke", "ok", ex=10)
        assert await good_client.get("voiceplane:acl:smoke") == "ok"
    finally:
        await good_client.delete("voiceplane:acl:smoke")
        await good_client.aclose()


# ---------------------------------------------------------------------------
# 2. Atomic Lua rate limiting under real concurrency
# ---------------------------------------------------------------------------


async def test_valkey_rate_limit_atomic_burst(real_valkey: aioredis.Redis) -> None:
    limit = 10
    total = 25

    async def _attempt() -> int:
        try:
            await enforce_rate_limit(
                real_valkey,
                bucket="login",
                identifier="203.0.113.42",
                limit_per_minute=limit,
            )
            return 200
        except HTTPException as exc:
            assert exc.status_code == 429
            assert exc.headers is not None
            assert int(exc.headers["Retry-After"]) >= 1
            return 429

    results = await asyncio.gather(*(_attempt() for _ in range(total)))
    assert results.count(200) == limit
    assert results.count(429) == total - limit

    # Verify the Lua script set a bounded TTL on the counter key
    keys = [k async for k in real_valkey.scan_iter("voiceplane:rl:login:203.0.113.42:*")]
    assert len(keys) == 1
    ttl = await real_valkey.ttl(keys[0])
    assert 1 <= ttl <= 65


# ---------------------------------------------------------------------------
# 3. Session logout & account-disable revocations in real Valkey
# ---------------------------------------------------------------------------


async def test_valkey_jwt_and_user_session_revocations(
    real_valkey: aioredis.Redis, tmp_path: Path, k8s: Any
) -> None:
    store = SessionStore(f"sqlite+aiosqlite:///{tmp_path / 'revocation.db'}")
    app = create_gateway_app(
        settings=GatewaySettings(
            auth_mode="enforced",
            cookie_secure=False,
            jwt_secret="valkey-real-jwt-secret-0123456789abcdef",
            jwt_ttl_seconds=120,
            admin_email="admin@valkey.test",
            admin_password="AdminPassword!12345",
            recording_storage_dir=str(tmp_path / "recordings"),
        ),
        redis_client=real_valkey,
        k8s_client=k8s,
        session_store=store,
    )

    try:
        async with app.router.lifespan_context(app):
            ctx = app.state.ctx
            user = await store.get_user_by_email("admin@valkey.test")
            assert user is not None

            tok_a = mint_user_jwt(
                ctx.settings.jwt_secret,
                user.id,
                user.email,
                user.name,
                user.role,
                ttl=120,
                password_hash=user.password_hash,
            )
            tok_b = mint_user_jwt(
                ctx.settings.jwt_secret,
                user.id,
                user.email,
                user.name,
                user.role,
                ttl=120,
                password_hash=user.password_hash,
            )

            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                # Both JWTs work before revocation
                assert (
                    await client.get("/auth/me", headers={"Authorization": f"Bearer {tok_a}"})
                ).status_code == 200
                assert (
                    await client.get("/auth/me", headers={"Authorization": f"Bearer {tok_b}"})
                ).status_code == 200

                # Single-token logout revokes only tok_a's jti in real Valkey with TTL
                await revoke_user_jwt(ctx, tok_a)
                r_a = await client.get("/auth/me", headers={"Authorization": f"Bearer {tok_a}"})
                r_b = await client.get("/auth/me", headers={"Authorization": f"Bearer {tok_b}"})
                assert r_a.status_code == 401
                assert r_b.status_code == 200

                # Confirm jti key exists with positive TTL
                jti_keys = [k async for k in real_valkey.scan_iter(_revoked_jwt_key("*"))]
                assert len(jti_keys) == 1
                assert 1 <= await real_valkey.ttl(jti_keys[0]) <= 125

                # Account-wide session revocation kills tok_b immediately
                await revoke_user_sessions(ctx, user.id)
                cutoff_ttl = await real_valkey.ttl(_sessions_revoked_key(user.id))
                assert 1 <= cutoff_ttl <= 125
                assert (
                    await client.get("/auth/me", headers={"Authorization": f"Bearer {tok_b}"})
                ).status_code == 401

                # A fresh token minted strictly after the cutoff second is accepted again
                await asyncio.sleep(1.1)
                tok_fresh = mint_user_jwt(
                    ctx.settings.jwt_secret,
                    user.id,
                    user.email,
                    user.name,
                    user.role,
                    ttl=120,
                    password_hash=user.password_hash,
                )
                assert (
                    await client.get("/auth/me", headers={"Authorization": f"Bearer {tok_fresh}"})
                ).status_code == 200
    finally:
        await store.close()


# ---------------------------------------------------------------------------
# 4. SAML 2.0 GETDEL request binding & SET NX EX replay cache on real Valkey
# ---------------------------------------------------------------------------


def _make_saml_idp() -> tuple[rsa.RSAPrivateKey, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "valkey-idp")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(42)
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=1))
        .sign(key, hashes.SHA256())
    )
    return key, cert.public_bytes(serialization.Encoding.PEM).decode("ascii")


def _signed_saml_response_b64(
    cfg: GatewaySettings,
    key: rsa.RSAPrivateKey,
    cert_pem: str,
    *,
    assertion_id: str,
    in_response_to: str,
) -> str:
    now = dt.datetime.now(dt.UTC)
    issue_instant = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    not_on_or_after = (now + dt.timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    acs_url = cfg.resolved_saml_acs_url()
    sp_entity_id = cfg.resolved_saml_sp_entity_id()
    idp = cfg.saml_idp_entity_id

    xml_str = f"""
    <samlp:Response xmlns:samlp="{saml.NS_SAMLP}" xmlns:saml="{saml.NS_SAML}"
        ID="_resp_{assertion_id}" Version="2.0" IssueInstant="{issue_instant}"
        Destination="{acs_url}" InResponseTo="{in_response_to}">
      <saml:Issuer>{idp}</saml:Issuer>
      <samlp:Status>
        <samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/>
      </samlp:Status>
      <saml:Assertion ID="{assertion_id}" Version="2.0" IssueInstant="{issue_instant}">
        <saml:Issuer>{idp}</saml:Issuer>
        <saml:Subject>
          <saml:NameID>alice@example.com</saml:NameID>
          <saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">
            <saml:SubjectConfirmationData InResponseTo="{in_response_to}"
                NotOnOrAfter="{not_on_or_after}" Recipient="{acs_url}"/>
          </saml:SubjectConfirmation>
        </saml:Subject>
        <saml:Conditions NotOnOrAfter="{not_on_or_after}">
          <saml:AudienceRestriction>
            <saml:Audience>{sp_entity_id}</saml:Audience>
          </saml:AudienceRestriction>
        </saml:Conditions>
      </saml:Assertion>
    </samlp:Response>
    """.strip()

    root = LET.fromstring(xml_str.encode("utf-8"))
    signer = XMLSigner(
        method=methods.enveloped,
        signature_algorithm="rsa-sha256",
        digest_algorithm="sha256",
        c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#",
    )
    signed = signer.sign(root, key=key, cert=cert_pem)
    return base64.b64encode(LET.tostring(signed, encoding="utf-8")).decode("ascii")


async def test_valkey_saml_getdel_and_replay_race(real_valkey: aioredis.Redis) -> None:
    key, cert_pem = _make_saml_idp()
    cfg = GatewaySettings(
        saml_enabled=True,
        saml_idp_entity_id="https://idp.valkey.example/",
        saml_idp_sso_url="https://idp.valkey.example/sso",
        saml_idp_x509_cert=cert_pem,
        saml_allowed_domains="example.com",
        gateway_public_url="https://gw.valkey.example",
    )
    ctx = SimpleNamespace(settings=cfg, redis=real_valkey)

    # 1. AuthnRequest stored in real Valkey with TTL, consumed once via GETDEL
    _, req_id = await saml.build_authn_request_redirect(ctx)
    assert await real_valkey.ttl(saml._saml_req_key(req_id)) > 0

    b64_resp = _signed_saml_response_b64(
        cfg, key, cert_pem, assertion_id="_assert_valkey_1", in_response_to=req_id
    )
    res = await saml.validate_saml_response(ctx, b64_resp, bound_request_id=req_id)
    assert res.email == "alice@example.com"
    assert await real_valkey.get(saml._saml_req_key(req_id)) is None
    assert await real_valkey.ttl(saml._saml_replay_key("_assert_valkey_1")) >= 60

    # 2. Replaying with the same request ID fails at GETDEL
    with pytest.raises(HTTPException) as exc_req:
        await saml.validate_saml_response(ctx, b64_resp, bound_request_id=req_id)
    assert exc_req.value.status_code == 401
    assert "InResponseTo" in str(exc_req.value.detail)

    # 3. Even with a fresh AuthnRequest ID, reusing the same Assertion ID is blocked by SET NX EX
    _, req_id_2 = await saml.build_authn_request_redirect(ctx)
    replayed_assertion = _signed_saml_response_b64(
        cfg, key, cert_pem, assertion_id="_assert_valkey_1", in_response_to=req_id_2
    )
    with pytest.raises(HTTPException) as exc_replay:
        await saml.validate_saml_response(ctx, replayed_assertion, bound_request_id=req_id_2)
    assert exc_replay.value.status_code == 401
    assert "replay" in str(exc_replay.value.detail).lower()

    # 4. Concurrent race: 5 simultaneous requests carrying the exact same Assertion ID (with
    # distinct fresh AuthnRequests) -> SET NX EX guarantees strictly 1 winner.
    race_req_ids = [(await saml.build_authn_request_redirect(ctx))[1] for _ in range(5)]
    payloads = [
        (
            rid,
            _signed_saml_response_b64(
                cfg, key, cert_pem, assertion_id="_assert_valkey_race", in_response_to=rid
            ),
        )
        for rid in race_req_ids
    ]

    async def _try_validate(rid: str, b64: str) -> str:
        try:
            r = await saml.validate_saml_response(ctx, b64, bound_request_id=rid)
            return f"ok:{r.email}"
        except HTTPException as exc:
            return f"err:{exc.status_code}:{exc.detail}"

    outcomes = await asyncio.gather(*(_try_validate(rid, b64) for rid, b64 in payloads))
    winners = [o for o in outcomes if o.startswith("ok:")]
    losers = [o for o in outcomes if o.startswith("err:401:")]
    assert len(winners) == 1, outcomes
    assert len(losers) == 4, outcomes


# ---------------------------------------------------------------------------
# 5. Concurrent warm-pool claims, Lua ownership guards, and Pub/Sub cold start
# ---------------------------------------------------------------------------


async def test_valkey_concurrent_warm_pool_claims_and_release(
    real_valkey: aioredis.Redis, k8s: Any
) -> None:
    ns = "voiceplane-agents"
    agent = "valkey-pool-bot"
    rev = "rev-valkey-1"
    pool_size = 5
    spec = VoiceAgentSpec(
        image="voiceplane/runner-base:dev",
        scaling=ScalingSpec(
            minAgents=pool_size,
            maxAgents=pool_size,
            reusePolicy=ReusePolicy.NEVER,
            coldStartTimeoutSeconds=5,
        ),
    )

    op_sync = OperatorRedisSync(real_valkey)
    await op_sync.set_current_revision(ns, agent, rev)
    for idx in range(pool_size):
        pod_name = f"{agent}-{rev}-{idx}"
        k8s.pods[pod_name] = PodSummary(
            name=pod_name,
            namespace=ns,
            agentName=agent,
            revision=rev,
            state=PodState.WARM.value,
            podIp=f"10.244.0.{10 + idx}",
            ready=True,
            phase="Running",
        )
        registered = await op_sync.register_warm_pod(
            ns, agent, rev, pod_name, f"10.244.0.{10 + idx}", 8080
        )
        assert registered is True

    pool = PoolManager(real_valkey, k8s)

    # 20 concurrent claim_pod calls against 5 warm pods (maxAgents=5):
    # strictly 5 unique winners, 15 PoolSaturatedError, zero duplicate pod assignments.
    async def _claim(i: int) -> tuple[str, str]:
        try:
            claimed = await pool.claim_pod(ns, agent, spec, session_id=f"sess-race-{i}")
            return "claimed", claimed.pod_name
        except PoolSaturatedError:
            return "full", ""

    results = await asyncio.gather(*(_claim(i) for i in range(20)))
    claimed_pods = [pod for status, pod in results if status == "claimed"]
    full_count = sum(1 for status, _ in results if status == "full")

    assert len(claimed_pods) == pool_size, results
    assert len(set(claimed_pods)) == pool_size, f"Duplicate pod claim detected: {claimed_pods}"
    assert full_count == 15

    # Valkey active set and warm pool match exactly
    assert await real_valkey.scard(agent_active_set_key(ns, agent)) == pool_size
    assert await real_valkey.scard(warm_pool_key(ns, agent, rev)) == 0

    # Operator REGISTER_WARM_POD_LUA must refuse to re-register an owned active pod
    re_reg = await op_sync.register_warm_pod(ns, agent, rev, claimed_pods[0], "10.244.0.10", 8080)
    assert re_reg is False
    assert await real_valkey.exists(pod_owner_key(ns, claimed_pods[0])) == 1

    # Releasing one pod with a wrong session_id must be rejected atomically by RELEASE_POD_LUA
    owner_sid = await real_valkey.get(pod_owner_key(ns, claimed_pods[0]))
    assert owner_sid is not None
    wrong_release = await pool.release_pod(
        session_id="sess-wrong-owner",
        namespace=ns,
        agent=agent,
        pod_name=claimed_pods[0],
        revision=rev,
        reuse_policy=ReusePolicy.NEVER,
    )
    assert wrong_release is False
    assert await real_valkey.scard(agent_active_set_key(ns, agent)) == pool_size

    # Releasing pod[0] with ReusePolicy.NEVER frees its active-set slot and owner key
    ok_never = await pool.release_pod(
        session_id=owner_sid,
        namespace=ns,
        agent=agent,
        pod_name=claimed_pods[0],
        revision=rev,
        reuse_policy=ReusePolicy.NEVER,
    )
    assert ok_never is True
    assert await real_valkey.scard(agent_active_set_key(ns, agent)) == pool_size - 1
    assert await real_valkey.exists(pod_owner_key(ns, claimed_pods[0])) == 0

    # Releasing pod[1] with ReusePolicy.COOLDOWN returns it to the warm pool for immediate reuse
    owner_sid_1 = await real_valkey.get(pod_owner_key(ns, claimed_pods[1]))
    assert owner_sid_1 is not None
    ok_cool = await pool.release_pod(
        session_id=owner_sid_1,
        namespace=ns,
        agent=agent,
        pod_name=claimed_pods[1],
        revision=rev,
        reuse_policy=ReusePolicy.COOLDOWN,
        cooldown_seconds=60,
    )
    assert ok_cool is True
    assert await real_valkey.sismember(warm_pool_key(ns, agent, rev), claimed_pods[1]) == 1

    reused = await pool.claim_pod(ns, agent, spec, session_id="sess-reused-after-cooldown")
    assert reused.pod_name == claimed_pods[1]
    assert reused.claim_type == "warm"


async def test_valkey_pubsub_cold_start_wakeup(real_valkey: aioredis.Redis, k8s: Any) -> None:
    """Verify PoolManager cold-start waiter wakes immediately via real Valkey Pub/Sub."""
    ns = "voiceplane-agents"
    agent = "valkey-cold-bot"
    rev = "rev-cold-1"
    pod_name = f"{agent}-{rev}-0"
    spec = VoiceAgentSpec(
        image="voiceplane/runner-base:dev",
        scaling=ScalingSpec(
            minAgents=0,
            maxAgents=2,
            reusePolicy=ReusePolicy.NEVER,
            coldStartTimeoutSeconds=10,
        ),
    )

    op_sync = OperatorRedisSync(real_valkey)
    await op_sync.set_current_revision(ns, agent, rev)
    pool = PoolManager(real_valkey, k8s)

    listener_task = asyncio.create_task(pool.run_ready_listener())
    try:
        # Let psubscribe settle before launching cold-start claim
        await asyncio.sleep(0.2)

        async def _operator_provisions_pod() -> None:
            await asyncio.sleep(0.35)
            k8s.pods[pod_name] = PodSummary(
                name=pod_name,
                namespace=ns,
                agentName=agent,
                revision=rev,
                state=PodState.WARM.value,
                podIp="10.244.0.99",
                ready=True,
                phase="Running",
            )
            ok = await op_sync.register_warm_pod(
                ns, agent, rev, pod_name, "10.244.0.99", 8080, publish_ready=True
            )
            assert ok is True

        t0 = time.perf_counter()
        claimed, _ = await asyncio.gather(
            pool.claim_pod(ns, agent, spec, session_id="sess-cold-pubsub"),
            _operator_provisions_pod(),
        )
        elapsed = time.perf_counter() - t0
        assert claimed.pod_name == pod_name
        assert claimed.claim_type == "cold"
        assert elapsed < 3.0, f"Pub/Sub wakeup took too long ({elapsed:.2f}s)"
    finally:
        listener_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await listener_task
