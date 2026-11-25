"""Integration tests for the DB-backed durable webhook outbox & retry worker."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from voiceplane_gateway.config import GatewaySettings
from voiceplane_gateway.db import SessionStore
from voiceplane_gateway.main import create_gateway_app
from voiceplane_gateway.webhooks import (
    emit_event,
    process_due_webhook_deliveries,
)


def _sqlite_url(tmp_path: Path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'webhooks_durable.db'}"


async def test_durable_webhook_survives_gateway_restart_and_retries(
    tmp_path: Path, redis, k8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Events persisted before a Gateway restart are picked up and retried by the next boot."""
    db_url = _sqlite_url(tmp_path)
    attempts: list[tuple[str, dict[str, Any]]] = []

    async def flaky_post(
        ctx: Any, url: str, secret: str, event_type: str, payload: dict[str, Any]
    ) -> tuple[bool, int | None, str | None, bool]:
        attempts.append((event_type, payload))
        if len(attempts) == 1:
            return False, 503, "HTTP 503", True
        return True, 200, None, False

    monkeypatch.setattr("voiceplane_gateway.webhooks.attempt_webhook_post", flaky_post)
    monkeypatch.setattr("voiceplane_gateway.webhooks._DURABLE_RETRY_BACKOFF_SECONDS", (0.05, 0.05))

    # Gateway instance #1: worker disabled (simulates pod crashing right after emit_event())
    app1 = create_gateway_app(
        settings=GatewaySettings(
            auth_mode="optional",
            database_url=db_url,
            webhook_worker_enabled=False,
        ),
        redis_client=redis,
        k8s_client=k8s,
        enforce_security=False,
    )
    async with app1.router.lifespan_context(app1):
        ctx1 = app1.state.ctx
        hook = await ctx1.sessions.create_webhook(
            name="restart-hook",
            url="https://hooks.acme.example/events",
            events=["session.completed"],
            namespace="voiceplane-agents",
        )
        delivery_ids = await emit_event(
            ctx1,
            "session.completed",
            {"sessionId": "sess-survives-restart"},
            namespace="voiceplane-agents",
        )
        assert len(delivery_ids) == 1
        # Persisted durably before delivery even starts
        pending = await ctx1.sessions.get_webhook_delivery(delivery_ids[0])
        assert pending is not None
        assert pending.attempts == 0
        assert pending.success is False
        assert pending.next_retry_at is not None

    # Gateway instance #2: fresh process boots against same DB with worker enabled
    app2 = create_gateway_app(
        settings=GatewaySettings(
            auth_mode="optional",
            database_url=db_url,
            webhook_worker_enabled=True,
            webhook_poll_interval_seconds=0.05,
            webhook_max_attempts=3,
        ),
        redis_client=redis,
        k8s_client=k8s,
        enforce_security=False,
    )
    async with app2.router.lifespan_context(app2):
        ctx2 = app2.state.ctx
        # Wait for attempt 1 (503) + durable backoff + attempt 2 (200)
        deadline = asyncio.get_running_loop().time() + 5.0
        delivered = False
        while asyncio.get_running_loop().time() < deadline:
            row = await ctx2.sessions.get_webhook_delivery(delivery_ids[0])
            if row is not None and row.success:
                delivered = True
                break
            await asyncio.sleep(0.05)

        assert delivered, "Durable webhook worker did not complete delivery after restart"
        assert len(attempts) == 2
        assert attempts[0] == ("session.completed", {"sessionId": "sess-survives-restart"})

        async with AsyncClient(transport=ASGITransport(app=app2), base_url="http://test") as client:
            resp = await client.get(f"/v1/webhooks/{hook.id}/deliveries")
            assert resp.status_code == 200
            items = resp.json()
            assert len(items) == 1
            assert items[0]["success"] is True
            assert items[0]["statusCode"] == 200
            assert items[0]["attempts"] == 2


async def test_durable_webhook_lease_prevents_double_claim_and_recovers_after_expiry(
    tmp_path: Path,
) -> None:
    """Active lease blocks duplicate claims; expired lease allows another replica to recover."""
    store = SessionStore(_sqlite_url(tmp_path))
    await store.init_db()
    try:
        hook = await store.create_webhook(
            name="lease-hook",
            url="https://hooks.acme.example/lease",
            events=["*"],
            namespace="*",
        )
        t0 = datetime.now(UTC)
        ids = await store.enqueue_webhook_deliveries(
            [(hook.id, "agent.created", '{"name":"bot-1"}')],
            now=t0,
        )
        assert len(ids) == 1

        # Replica A claims the delivery with a 30s lease
        claimed_a = await store.claim_due_webhook_deliveries(limit=10, lease_seconds=30, now=t0)
        assert len(claimed_a) == 1
        assert claimed_a[0][0].id == ids[0]

        # Replica B polls 5s later while Replica A holds the lease -> gets nothing
        claimed_b = await store.claim_due_webhook_deliveries(
            limit=10, lease_seconds=30, now=t0 + timedelta(seconds=5)
        )
        assert claimed_b == []

        # Simulate Replica A crashing: after the 30s lease expires, Replica B reclaims it
        claimed_recovered = await store.claim_due_webhook_deliveries(
            limit=10, lease_seconds=30, now=t0 + timedelta(seconds=31)
        )
        assert len(claimed_recovered) == 1
        assert claimed_recovered[0][0].id == ids[0]
    finally:
        await store.close()


async def test_durable_webhook_stops_on_permanent_4xx_and_deleted_webhook(
    tmp_path: Path, redis, k8s, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Permanent 4xx errors and deleted webhooks stop retrying immediately."""
    db_url = _sqlite_url(tmp_path)
    calls = 0

    async def bad_request_post(
        ctx: Any, url: str, secret: str, event_type: str, payload: dict[str, Any]
    ) -> tuple[bool, int | None, str | None, bool]:
        nonlocal calls
        calls += 1
        return False, 404, "HTTP 404", False

    monkeypatch.setattr("voiceplane_gateway.webhooks.attempt_webhook_post", bad_request_post)

    app = create_gateway_app(
        settings=GatewaySettings(
            auth_mode="optional",
            database_url=db_url,
            webhook_worker_enabled=False,
        ),
        redis_client=redis,
        k8s_client=k8s,
        enforce_security=False,
    )
    async with app.router.lifespan_context(app):
        ctx = app.state.ctx
        hook1 = await ctx.sessions.create_webhook(
            name="perm-404",
            url="https://hooks.acme.example/missing",
            events=["*"],
            namespace="*",
        )
        hook2 = await ctx.sessions.create_webhook(
            name="to-delete",
            url="https://hooks.acme.example/gone",
            events=["*"],
            namespace="*",
        )
        ids = await emit_event(ctx, "session.started", {"sessionId": "s-perm"}, namespace="*")
        assert len(ids) == 2

        # Delete hook2 before the worker drains — cascades deletion of its queued deliveries
        await ctx.sessions.delete_webhook(hook2.id)
        assert await ctx.sessions.list_webhook_deliveries(hook2.id) == []

        processed = await process_due_webhook_deliveries(ctx, max_attempts=5)
        assert processed == 1
        assert calls == 1  # Only hook1 was POSTed; deleted hook2's delivery was removed cleanly

        d1 = (await ctx.sessions.list_webhook_deliveries(hook1.id))[0]
        assert d1.success is False
        assert d1.statusCode == 404
        assert d1.attempts == 1
        row1 = await ctx.sessions.get_webhook_delivery(d1.id)
        assert row1 is not None and row1.next_retry_at is None

        # Second drain finds zero remaining due items
        assert await process_due_webhook_deliveries(ctx, max_attempts=5) == 0
