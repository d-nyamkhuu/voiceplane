"""Carrier WebSocket ingress auth: only single-use typed tokens in URLs, static secrets only in
headers, and a Twilio signature that never stands in for the per-call token."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from types import SimpleNamespace
from typing import Any

import pytest
from gateway_profiles import STATIC_KEY_SETTINGS
from starlette.datastructures import URL, Headers
from voiceplane_common.auth import mint_session_token
from voiceplane_gateway.log_redaction import QueryStringSecretFilter, redact_url_secrets
from voiceplane_gateway.routes.public import (
    TELEPHONY_WS_TOKEN_TYPE,
    _authenticate_telephony_ws,
    _consume_telephony_token,
    _pop_handshake_token,
)
from voiceplane_gateway.transports.websocket import build_telephony_webhook_response

TELEPHONY_SECRET = "telephony-shared-secret-0123456789abcdef"
TWILIO_TOKEN = "twilio-auth-token-0123456789"
PUBLIC_URL = "http://gateway.test"


def _ws(path: str, headers: dict[str, str] | None = None) -> Any:
    return SimpleNamespace(url=URL(f"ws://gateway.test{path}"), headers=Headers(headers or {}))


def _twilio_sig(url: str) -> str:
    digest = hmac.new(TWILIO_TOKEN.encode(), url.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def _tel_token(ctx: Any, *, token_type: str = TELEPHONY_WS_TOKEN_TYPE) -> str:
    return mint_session_token(
        secret=ctx.settings.session_token_secret,
        session_id="tel-1",
        agent_name="voice-bot",
        namespace="voiceplane-agents",
        token_type=token_type,
    )


@pytest.fixture
async def ctx(gateway_app):
    app = gateway_app(
        **STATIC_KEY_SETTINGS,
        telephony_auth_secret=TELEPHONY_SECRET,
        twilio_auth_token=TWILIO_TOKEN,
        private_api_keys="sk-review-private-key-0123456789abcdef",
    )
    async with app.router.lifespan_context(app):
        yield app.state.ctx


async def test_static_secrets_are_refused_in_the_query_string(ctx) -> None:
    for secret in (
        TELEPHONY_SECRET,
        STATIC_KEY_SETTINGS["public_api_keys"],
        "sk-review-private-key-0123456789abcdef",
    ):
        res = await _authenticate_telephony_ws(
            ctx, _ws(f"/ws/telnyx?token={secret}"), "telnyx", secret
        )
        assert not res.ok, secret


async def test_static_secret_and_public_key_accepted_in_header_but_not_private_key(ctx) -> None:
    for cred in (TELEPHONY_SECRET, STATIC_KEY_SETTINGS["public_api_keys"]):
        res = await _authenticate_telephony_ws(
            ctx, _ws("/ws/telnyx", {"Authorization": f"Bearer {cred}"}), "telnyx", None
        )
        assert res.ok, cred
    res = await _authenticate_telephony_ws(
        ctx,
        _ws("/ws/telnyx", {"Authorization": "Bearer sk-review-private-key-0123456789abcdef"}),
        "telnyx",
        None,
    )
    assert not res.ok


async def test_telephony_token_is_single_use_typed_and_agent_bound(ctx) -> None:
    tok = _tel_token(ctx)
    res = await _authenticate_telephony_ws(ctx, _ws(f"/ws/telnyx?token={tok}"), "telnyx", tok)
    assert res.ok and res.token_agent == "voice-bot"
    assert res.allowed_namespaces == ("voiceplane-agents",)
    replay = await _authenticate_telephony_ws(ctx, _ws(f"/ws/telnyx?token={tok}"), "telnyx", tok)
    assert not replay.ok
    # A browser /ws/session token (type "session") is not a telephony token.
    browser_tok = _tel_token(ctx, token_type="session")
    assert not (await _consume_telephony_token(ctx, browser_tok)).ok


async def test_twilio_signature_alone_defers_to_the_start_event_token(ctx) -> None:
    path = "/ws/twilio?agent=voice-bot"
    sig = _twilio_sig(f"{PUBLIC_URL.replace('http', 'ws')}{path}")
    res = await _authenticate_telephony_ws(
        ctx, _ws(path, {"X-Twilio-Signature": sig}), "twilio", None
    )
    # The signature is replayable, so it grants nothing by itself.
    assert res.ok and res.token_deferred and res.allowed_namespaces == ()

    tok = _tel_token(ctx)
    call_data: dict[str, Any] = {
        "customParameters": {"agent": "voice-bot", "token": tok},
        "body": {"agent": "voice-bot", "token": tok},
    }
    assert _pop_handshake_token(call_data) == tok
    assert "token" not in call_data["customParameters"] and "token" not in call_data["body"]
    assert (await _consume_telephony_token(ctx, tok)).ok
    assert not (await _consume_telephony_token(ctx, tok)).ok

    bad = await _authenticate_telephony_ws(
        ctx, _ws(path, {"X-Twilio-Signature": "forged"}), "twilio", None
    )
    assert not bad.ok


def test_twiml_carries_the_token_as_a_stream_parameter() -> None:
    body, _ = build_telephony_webhook_response(
        provider="twilio",
        ws_url="wss://voice.example.com/ws/twilio",
        agent_name="voice-bot",
        token="tok.abc",
        namespace="team-a",
    )
    assert '<Parameter name="token" value="tok.abc"/>' in body


def test_access_log_filter_redacts_query_tokens() -> None:
    assert (
        redact_url_secrets("/ws/twilio?agent=a&token=abc.def&x=1")
        == "/ws/twilio?agent=a&token=[REDACTED]&x=1"
    )
    record = logging.LogRecord(
        "uvicorn.error",
        logging.INFO,
        __file__,
        1,
        '%s - "WebSocket %s" [accepted]',
        (("1.2.3.4", 5), "/ws/telnyx?token=secret-value"),
        None,
    )
    QueryStringSecretFilter().filter(record)
    assert "secret-value" not in record.getMessage()
    assert any(
        isinstance(f, QueryStringSecretFilter) for f in logging.getLogger("uvicorn.access").filters
    )
