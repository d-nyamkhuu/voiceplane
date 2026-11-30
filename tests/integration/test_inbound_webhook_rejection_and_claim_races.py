"""Inbound carrier/LiveKit webhooks are rejected unless correctly signed (and never claim a pod
when rejected), and concurrent claimers never share one warm pod."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import urlencode

import jwt
import pytest
from voiceplane_common.crd import VoiceAgentSpec

LK_KEY = "lk-reject-key-123"
LK_SECRET = "lk-reject-secret-32-chars-minimum!!"
TWILIO_TOKEN = "twilio-reject-auth-token-0123456789"
PUBLIC_URL = "https://voice.acme.example"
SETTINGS: dict[str, Any] = {
    "auth_mode": "enforced",
    "jwt_secret": "rej-jwt-secret-32-chars-minimum-ok!!",
    "session_token_secret": "rej-sess-secret-32-chars-minimum-ok!",
    "internal_auth_secret": "rej-internal-secret-32-chars-min-ok!",
    "gateway_public_url": PUBLIC_URL,
    "admin_email": "admin@voiceplane.local",
    "admin_password": "StrongAdminPassword123!",
    "livekit_enabled": True,
    "livekit_api_key": LK_KEY,
    "livekit_api_secret": LK_SECRET,
    "twilio_auth_token": TWILIO_TOKEN,
}

_PAYLOAD = json.dumps(
    {
        "event": "participant_joined",
        "room": {
            "name": "reject-room-1",
            "metadata": json.dumps({"agentName": "rej-bot", "namespace": "voiceplane-agents"}),
        },
        "participant": {"identity": "sip_+15550001111", "kind": "SIP"},
    }
).encode()


def _sha(body: bytes) -> str:
    return base64.b64encode(hashlib.sha256(body).digest()).decode()


def _lk_jwt(**overrides: Any) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "iss": LK_KEY,
        "nbf": now - 5,
        "exp": now + 60,
        "sha256": _sha(_PAYLOAD),
    }
    secret = overrides.pop("secret", LK_SECRET)
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, secret, algorithm="HS256")


_LIVEKIT_REJECTIONS = {
    "tampered body": (_PAYLOAD.replace(b"SIP", b"sip"), _lk_jwt()),
    "wrong secret": (_PAYLOAD, _lk_jwt(secret="some-other-secret-32-chars-minimum!!")),
    "wrong issuer": (_PAYLOAD, _lk_jwt(iss="attacker-key")),
    "expired": (_PAYLOAD, _lk_jwt(exp=int(time.time()) - 120, nbf=int(time.time()) - 300)),
    "missing sha256": (_PAYLOAD, _lk_jwt(sha256=None)),
    "alg none": (
        _PAYLOAD,
        jwt.encode({"iss": LK_KEY, "sha256": _sha(_PAYLOAD)}, key=None, algorithm="none"),
    ),
    "no header": (_PAYLOAD, None),
}


@pytest.fixture
async def gateway(gateway_app, asgi_client, register_warm_pod, k8s, redis, monkeypatch):
    app = gateway_app(**SETTINGS)
    monkeypatch.setattr(
        "voiceplane_gateway.routes.public._activate_claimed_pod", AsyncMock(return_value=None)
    )
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        agent = await k8s.upsert_agent("rej-bot", VoiceAgentSpec(image="repo/bot:v1"))
        await register_warm_pod(
            "voiceplane-agents", "rej-bot", agent.revision, "rej-pod-1", current=True
        )

        def pod_state() -> str:
            return k8s.pod_labels("voiceplane-agents", "rej-pod-1")["voiceplane.io/state"]

        yield client, pod_state


@pytest.mark.parametrize("case", sorted(_LIVEKIT_REJECTIONS))
async def test_livekit_webhook_rejections_never_claim_a_pod(case: str, gateway, redis) -> None:
    client, pool = gateway
    body, token = _LIVEKIT_REJECTIONS[case]
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = token
    r = await client.post("/v1/public/webhooks/livekit", content=body, headers=headers)
    assert r.status_code == 401, (case, r.text)
    assert pool() == "warm"


async def test_livekit_webhook_valid_signature_does_claim(gateway, redis) -> None:
    """Control case: the same request, correctly signed, dispatches the warm pod."""
    client, pool = gateway
    r = await client.post(
        "/v1/public/webhooks/livekit",
        content=_PAYLOAD,
        headers={"Authorization": _lk_jwt(), "Content-Type": "application/json"},
    )
    assert r.status_code == 200 and r.json()["dispatched"] is True, r.text
    assert pool() == "active"


def _twilio_signature(url: str, params: dict[str, str], token: str = TWILIO_TOKEN) -> str:
    msg = url + "".join(f"{k}{v}" for k, v in sorted(params.items()))
    return base64.b64encode(hmac.new(token.encode(), msg.encode(), hashlib.sha1).digest()).decode()


@pytest.mark.parametrize("case", ["forged", "missing", "params tampered", "other url"])
async def test_twilio_http_webhook_rejects_bad_signatures(case: str, gateway, redis) -> None:
    client, pool = gateway
    path = "/v1/public/webhooks/voiceplane-agents/rej-bot/twilio"
    params = {"CallSid": "CA123", "From": "+15550001111", "To": "+15559990000"}
    good = _twilio_signature(f"{PUBLIC_URL}{path}", params)
    sig = {
        "forged": base64.b64encode(b"x" * 20).decode(),
        "missing": None,
        "params tampered": good,
        "other url": _twilio_signature(f"{PUBLIC_URL}/v1/public/webhooks/x/y/twilio", params),
    }[case]
    sent = {**params, "To": "+19005550000"} if case == "params tampered" else params
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    if sig is not None:
        headers["X-Twilio-Signature"] = sig
    r = await client.post(path, content=urlencode(sent), headers=headers)
    assert r.status_code == 401, (case, r.text)
    assert pool() == "warm"

    # Control: the genuine signature is accepted (TwiML comes back).
    if case == "forged":
        headers["X-Twilio-Signature"] = good
        ok = await client.post(path, content=urlencode(params), headers=headers)
        assert ok.status_code == 200, ok.text
        assert "<Stream" in ok.text


async def test_concurrent_claimers_on_two_replicas_never_share_a_warm_pod(k8s, make_pool) -> None:
    """Two Gateway replicas (two watch caches) race 25 claims for 3 warm pods: the JSON
    Patch ``test`` on the state label lets exactly one claim win each pod."""
    await k8s.upsert_agent("race-bot", VoiceAgentSpec(image="img:1"), namespace="voiceplane-agents")
    for i in range(3):
        k8s.add_pod("voiceplane-agents", f"race-pod-{i}", agent="race-bot", revision="rev1")
    replicas = [await make_pool(), await make_pool()]

    async def claim(n: int) -> Any:
        pool = replicas[n % 2]
        return await pool._claim_warm("voiceplane-agents", "race-bot", "rev1", f"sess-{n}")

    results = await asyncio.gather(*(claim(n) for n in range(25)))
    winners = [r for r in results if r is not None]
    assert sorted(w.name for w in winners) == ["race-pod-0", "race-pod-1", "race-pod-2"]
    owners = {
        k8s.pod_labels("voiceplane-agents", f"race-pod-{i}")["voiceplane.io/session-id"]
        for i in range(3)
    }
    assert owners == {w.session_id for w in winners} and len(owners) == 3
