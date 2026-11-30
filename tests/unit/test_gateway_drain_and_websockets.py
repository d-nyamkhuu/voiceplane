"""Gateway readiness, graceful drain and the count of proxied WebSockets."""

from __future__ import annotations

import asyncio
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from voiceplane_common.models import SessionRecordResponse
from voiceplane_gateway.routes.public import (
    websocket_session_proxy,
    websocket_telephony_proxy,
)
from voiceplane_gateway.transports import websocket as ws_transport

# ---------- readiness is local, draining fails it ----------


async def test_readyz_draining_and_dependency_outage(
    tmp_path, gateway_app, asgi_client, monkeypatch
) -> None:
    from unittest.mock import AsyncMock

    import voiceplane_gateway.drain as drain

    monkeypatch.setattr(drain, "DRAIN_FILE", tmp_path / "draining")
    app = gateway_app(auth_mode="optional", dashboard_dist_dir=str(tmp_path / "no-dist"))
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        app.state.ctx.sessions.ping = AsyncMock(side_effect=ConnectionError("db down"))
        res = await client.get("/readyz")
        assert res.status_code == 200 and res.json()["status"] == "degraded"
        drain.mark_draining()
        res = await client.get("/readyz")
        assert res.status_code == 503
        assert res.json()["status"] == "draining"
        assert res.json()["activeWebsockets"] == 0


def test_drain_returns_once_no_websockets_remain(tmp_path, monkeypatch) -> None:
    import voiceplane_gateway.drain as drain

    monkeypatch.setattr(drain, "DRAIN_FILE", tmp_path / "draining")
    monkeypatch.setattr(drain, "_ENDPOINT_PROPAGATION_SECONDS", 0.0)
    counts = iter([2, 1, 0])
    monkeypatch.setattr(drain, "_active_websockets", lambda _url: next(counts))
    assert drain.drain(budget_seconds=5, url="http://x/readyz", poll_seconds=0.0) == 0
    assert drain.is_draining()


# ---------- drain file cleanup on startup, fast draining /readyz, None retry ----------


async def test_lifespan_clears_stale_drain_file_and_readyz_short_circuits_when_draining(
    tmp_path: Path, gateway_app, asgi_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    import voiceplane_gateway.drain as drain_mod

    marker = tmp_path / "draining"
    monkeypatch.setattr(drain_mod, "DRAIN_FILE", marker)
    # Simulate a leftover /tmp drain marker from a previous probe-restarted container
    marker.write_text("stale", encoding="utf-8")
    assert marker.exists()

    app = gateway_app(auth_mode="optional", dashboard_dist_dir=str(tmp_path / "no-dist"))
    async with app.router.lifespan_context(app), asgi_client(app) as client:
        assert not marker.exists()
        ok = await client.get("/readyz")
        assert ok.status_code == 200
        assert ok.json()["status"] == "ready"

        # While draining, /readyz must NOT wait on slow/hanging Redis or Postgres pings
        async def _hang():
            await asyncio.sleep(30)

        app.state.ctx.redis.ping = _hang
        app.state.ctx.sessions.ping = _hang
        drain_mod.mark_draining()

        t0 = time.monotonic()
        draining_res = await client.get("/readyz")
        elapsed = time.monotonic() - t0
        assert draining_res.status_code == 503
        assert draining_res.json()["status"] == "draining"
        assert draining_res.json()["activeWebsockets"] == 0
        assert elapsed < 0.5


def test_drain_keeps_waiting_when_readyz_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import voiceplane_gateway.drain as drain_mod

    monkeypatch.setattr(drain_mod, "DRAIN_FILE", tmp_path / "draining")
    monkeypatch.setattr(drain_mod, "_ENDPOINT_PROPAGATION_SECONDS", 0.0)

    # Transient None (timeout/blip) must NOT cause drain() to exit early!
    polls = iter([2, None, None, 1, 0])
    seen = 0

    def _fake_active(_url: str) -> int | None:
        nonlocal seen
        seen += 1
        return next(polls)

    monkeypatch.setattr(drain_mod, "_active_websockets", _fake_active)
    assert (
        drain_mod.drain(budget_seconds=5.0, url="http://127.0.0.1:8000/readyz", poll_seconds=0.0)
        == 0
    )
    assert seen == 5

    # Persistent None waits until budget_seconds expires instead of exiting immediately
    monkeypatch.setattr(drain_mod, "_active_websockets", lambda _url: None)
    t0 = time.monotonic()
    res = drain_mod.drain(
        budget_seconds=0.05, url="http://127.0.0.1:8000/readyz", poll_seconds=0.01
    )
    assert res == 0
    assert time.monotonic() - t0 >= 0.04


# ---------- /ws/session connect failure cleanup & ACTIVE_PROXIED_WEBSOCKETS ----------


async def test_ws_session_proxy_finishes_on_connect_error_and_counts_from_accept(
    redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    from voiceplane_common.auth import mint_session_token

    secret = "ws-test-session-token-secret-32chars"
    sid = "ws-sess-1"
    tok = mint_session_token(
        secret=secret, session_id=sid, agent_name="bot", namespace="acme", ttl_seconds=60
    )
    active_sess = SessionRecordResponse(
        sessionId=sid,
        agentName="bot",
        namespace="acme",
        podName="bot-pod-1",
        revision="r1",
        transport="websocket",
        status="active",
        startedAt=datetime.now(UTC),
    )
    claimed = SimpleNamespace(
        pod_name="bot-pod-1",
        namespace="acme",
        agent_name="bot",
        revision="r1",
        ws_base_url="ws://10.0.0.5:8080",
    )
    finish_mock = AsyncMock(return_value=active_sess)
    monkeypatch.setattr("voiceplane_gateway.routes.public.finish_session", finish_mock)

    observed_during_connect: list[int] = []

    async def _failing_connect(*_args, **_kwargs):
        observed_during_connect.append(ws_transport.ACTIVE_PROXIED_WEBSOCKETS)
        raise OSError("connection refused")

    monkeypatch.setattr(
        "voiceplane_gateway.transports.websocket._proxy_websocket_to_pod", _failing_connect
    )

    ctx = SimpleNamespace(
        settings=SimpleNamespace(session_token_secret=secret),
        redis=redis,
        pool=SimpleNamespace(get_session_pod=AsyncMock(return_value=claimed)),
        sessions=SimpleNamespace(get_session=AsyncMock(return_value=active_sess)),
    )
    fake_ws = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)),
        accept=AsyncMock(),
        close=AsyncMock(),
    )

    assert ws_transport.ACTIVE_PROXIED_WEBSOCKETS == 0
    await websocket_session_proxy(fake_ws, sid, token=tok)  # type: ignore[arg-type]
    # Counted exactly once (not 0 and not 2!) during pod connect, then back to 0
    assert observed_during_connect == [1]
    assert ws_transport.ACTIVE_PROXIED_WEBSOCKETS == 0
    # finish_session called on pod connect failure
    finish_mock.assert_awaited_once()
    assert finish_mock.await_args.kwargs["status"] == "error"
    assert finish_mock.await_args.kwargs["stop_runner"] is True


async def test_telephony_ws_counts_active_during_handshake_before_pod_connect(
    redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed_during_handshake: list[int] = []

    async def _handshake(*_args, **_kwargs):
        observed_during_handshake.append(ws_transport.ACTIVE_PROXIED_WEBSOCKETS)
        raise TimeoutError("no start event")

    monkeypatch.setattr("voiceplane_gateway.routes.public.read_telephony_handshake", _handshake)
    monkeypatch.setattr(
        "voiceplane_gateway.routes.public._authenticate_telephony_ws",
        AsyncMock(return_value=SimpleNamespace(ok=True, token_deferred=False)),
    )
    monkeypatch.setattr(
        "voiceplane_gateway.routes.public.enforce_rate_limit", AsyncMock(return_value=None)
    )
    ctx = SimpleNamespace(
        settings=SimpleNamespace(rate_limit_start_rpm=100),
        redis=redis,
    )
    fake_ws = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(ctx=ctx)),
        scope={},
        headers={},
        client=SimpleNamespace(host="127.0.0.1"),
        accept=AsyncMock(),
        close=AsyncMock(),
    )

    assert ws_transport.ACTIVE_PROXIED_WEBSOCKETS == 0
    await websocket_telephony_proxy(fake_ws, "twilio")  # type: ignore[arg-type]
    assert observed_during_handshake == [1]
    assert ws_transport.ACTIVE_PROXIED_WEBSOCKETS == 0
