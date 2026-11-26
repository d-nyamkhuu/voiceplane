"""Durable webhook claiming across gateway replicas: concurrent pollers never claim the same
delivery, on SQLite (conditional UPDATE) and on PostgreSQL (``FOR UPDATE SKIP LOCKED``)."""

from __future__ import annotations

import asyncio
from collections import Counter
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from voiceplane_gateway.db import SessionStore, WebhookDeliveryRow

_DELIVERIES = 40


async def _seed(store: SessionStore, now: datetime) -> set[str]:
    hook = await store.create_webhook(
        name="race-hook", url="https://hooks.acme.example/race", events=["*"], namespace="*"
    )
    ids = await store.enqueue_webhook_deliveries(
        [(hook.id, "agent.created", f'{{"n":{i}}}') for i in range(_DELIVERIES)], now=now
    )
    return set(ids)


async def test_concurrent_replicas_claim_each_delivery_exactly_once(db_url: str) -> None:
    replicas = [SessionStore(db_url) for _ in range(3)]
    await replicas[0].init_db()
    try:
        t0 = datetime.now(UTC)
        expected = await _seed(replicas[0], t0)

        async def poll(store: SessionStore) -> list[str]:
            claimed = await store.claim_due_webhook_deliveries(limit=5, lease_seconds=60, now=t0)
            return [row.id for row, _hook in claimed]

        claims: Counter[str] = Counter()
        for _ in range(10):  # 3 replicas x 4 pollers each, per round
            rounds = await asyncio.gather(*(poll(s) for s in replicas for _ in range(4)))
            got = [d for batch in rounds for d in batch]
            claims.update(got)
            if not got:
                break

        assert {d for d, n in claims.items() if n > 1} == set()
        assert set(claims) == expected
        # Every claimed row now carries the lease, so a poll inside it finds nothing.
        assert await replicas[1].claim_due_webhook_deliveries(now=t0 + timedelta(seconds=5)) == []
    finally:
        for s in replicas:
            await s.close()


@pytest.mark.postgres
async def test_postgres_claim_skips_rows_locked_by_another_replica(postgres_url: str) -> None:
    """A replica mid-claim holds row locks; another replica skips those rows instead of waiting
    for them (SKIP LOCKED) and instead of claiming them twice."""
    a, b = SessionStore(postgres_url), SessionStore(postgres_url)
    await a.init_db()
    try:
        t0 = datetime.now(UTC)
        expected = await _seed(a, t0)

        async with a.session_factory() as held:
            locked = (
                (
                    await held.execute(
                        select(WebhookDeliveryRow.id)
                        .order_by(WebhookDeliveryRow.next_retry_at.asc(), WebhookDeliveryRow.id)
                        .limit(10)
                        .with_for_update()
                    )
                )
                .scalars()
                .all()
            )
            assert len(locked) == 10
            # Without SKIP LOCKED this would block until ``held`` ends (and hit the timeout).
            claimed = await asyncio.wait_for(
                b.claim_due_webhook_deliveries(limit=_DELIVERIES, now=t0), timeout=10
            )
            claimed_ids = {row.id for row, _ in claimed}
            assert claimed_ids == expected - set(locked)
            await held.rollback()

        rest = await b.claim_due_webhook_deliveries(limit=_DELIVERIES, now=t0)
        assert {row.id for row, _ in rest} == set(locked)
    finally:
        await a.close()
        await b.close()
